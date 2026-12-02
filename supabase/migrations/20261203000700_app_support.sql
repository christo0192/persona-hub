-- Functions and reference data the app's screens need beyond milestone 1 (design 5.2, 9).
--
-- Adds, under the same rules as every api function (security definer, owner hub_api,
-- search_path '', first statement private.current_access(), then the rate limit, scope through
-- private.in_scope, no dynamic SQL, execute for authenticated only):
--   me, lead_filter_options, home_breakdown, personas, persona_page          (any role)
--   admin_list_program_facts, admin_save_program_fact, admin_set_program_fact_state,
--   admin_list_playbook_snippets, admin_save_playbook_snippet, admin_set_playbook_snippet_state,
--   admin_access_log                                                          (admin, leadership)
--   admin_list_users, admin_list_people, admin_list_work_days, admin_ops_status,
--   admin_resume_queue                                                        (admin)
-- and replaces api.open_lead with a version that also returns each item's detail and the lead's
-- objection exchanges (the lead page's "objections so far": advisor reply and outcome).
--
-- Reference data:
--   app.taxonomy_label   display labels for category, objection theme and approach codes;
--   app.persona          four more approved-definition columns (portrait, confirm_by_asking,
--                        mix_up_with, mix_up_note); worker.persona is recreated to match;
--   app.program_fact     the read policy now also requires approved_at (a draft is never shown).
--   private.lead_insight search_tsv no longer indexes card.story (display only, not searchable);
--                        worker.lead_insight is recreated to match.
--
-- Rate limits: three new actions, 'me', 'options' and 'persona', 600 an hour each.
-- home_breakdown shares 'home' with home_counts; every admin_* function shares 'admin'.

set role hub_api;

-- ---------------------------------------------------------------------------
-- Rate-limit actions
-- ---------------------------------------------------------------------------

alter table private.rate_limit drop constraint rate_limit_action_check;
alter table private.rate_limit add constraint rate_limit_action_check check (action in
  ('list', 'search', 'home', 'open', 'calls', 'mark', 'fresh', 'admin', 'me', 'options', 'persona'));

insert into private.rate_limit (action, per_hour) values ('me', 600), ('options', 600), ('persona', 600);

-- ---------------------------------------------------------------------------
-- Reference tables
-- ---------------------------------------------------------------------------

-- Labels for codes the analysis writes (lead_item.category, objection themes, approach codes).
-- Loaded from the approved taxonomy by an operator; no lead-level text.
create table app.taxonomy_label (
  code             text primary key check (code ~ '^[A-Z][A-Z0-9_]{1,31}$'),
  kind             text not null check (kind in
                     ('pain', 'motivation', 'gap', 'outcome', 'objection', 'question', 'approach', 'other')),
  label            text not null check (length(label) between 1 and 200),
  description      text check (length(description) <= 1000),
  taxonomy_version text check (length(taxonomy_version) <= 40)
);
alter table app.taxonomy_label enable row level security;
revoke all on app.taxonomy_label from public, anon, authenticated, service_role;
grant select on app.taxonomy_label to authenticated;
create policy taxonomy_label_read on app.taxonomy_label
  for select to authenticated
  using ((select app.can_read_reference()));

-- More of the approved persona definition, shown in the persona playbook and "How to spot".
-- worker.persona is a select * view, so it is recreated with the new columns (see 0600).
drop view worker.persona;
alter table app.persona
  add column portrait          text check (length(portrait) <= 300),
  add column confirm_by_asking text check (length(confirm_by_asking) <= 1000),
  add column mix_up_with       text references app.persona (pid) on delete set null,
  add column mix_up_note       text check (length(mix_up_note) <= 1000);
create view worker.persona as select * from app.persona;
revoke all on worker.persona from public, anon, authenticated, service_role;
grant select on worker.persona to hub_worker;

-- A program fact is shown only once approved (a draft written on the Admin page stays hidden).
drop policy program_fact_read on app.program_fact;
create policy program_fact_read on app.program_fact
  for select to authenticated
  using ((select app.can_read_reference()) and approved_at is not null
         and (valid_to is null or valid_to > now()) and valid_from <= now());

-- ---------------------------------------------------------------------------
-- api.me: the signed-in user, for the sidebar profile block and the app shell
-- ---------------------------------------------------------------------------
create function api.me()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v          private.access_ctx;
  v_name     text;
  v_email    text;
  v_mgr_id   bigint;
  v_mgr_name text;
  v_reports  bigint;
  v_leads    bigint;
  v_maint    boolean;
begin
  v := private.current_access();
  perform private.rate_check(v, 'me');

  select p.name, p.email into v_name, v_email from private.person p where p.person_id = v.person_id;
  select m.person_id, m.name into v_mgr_id, v_mgr_name
  from private.person p
  join private.person m on m.email = p.manager_email
  where p.person_id = v.person_id;
  select count(*) into v_reports
  from private.person r
  where r.is_active and v_email is not null and r.manager_email = v_email;
  select count(*) into v_leads from private.lead l where private.in_scope(l, v);
  select coalesce(bool_or(f.value = 'true'::jsonb), false) into v_maint
  from private.app_flag f where f.name = 'maintenance';

  return jsonb_build_object(
    'user_id', v.user_id,
    'email', v.email,
    'person_id', v.person_id,
    'name', v_name,
    'role', v.app_role,
    'pod', v.pod,
    'manager', case when v_mgr_id is not null
                    then jsonb_build_object('person_id', v_mgr_id, 'name', v_mgr_name) end,
    'reports', v_reports,
    'scope', case v.app_role when 'pa' then 'own' when 'manager' then 'team' else 'all' end,
    'leads_in_scope', v_leads,
    'maintenance', v_maint,
    'today', private.today_ist());
end
$$;

-- ---------------------------------------------------------------------------
-- api.lead_filter_options: every choice the leads list offers, matching list_leads exactly
-- ---------------------------------------------------------------------------
-- buckets/statuses -> list_leads "buckets"/"statuses"; stages -> "stages"; todo -> "todo";
-- personas -> "personas"; pods -> "pod"; pas -> "pa". Counts are leads in the caller's scope.
-- Pods and PAs: none for a PA; the PAs owning leads in scope for a manager; pods and PAs for
-- leadership and admin, where p_pod narrows the PA list to owners of leads in that pod.
create function api.lead_filter_options(p_pod text default null)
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
    select p.lead_id, min(private.promise_due(p.due_on, p.made_on)) as due
    from private.promise p
    where p.state = 'open'
      and not exists (
        select 1 from private.promise_mark m where m.lead_id = p.lead_id and m.promise_key = p.promise_key)
    group by p.lead_id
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

-- ---------------------------------------------------------------------------
-- api.home_breakdown: the lists and tables on the home page (home_counts has the figures)
-- ---------------------------------------------------------------------------
create function api.home_breakdown()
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
    select p.lead_id, min(private.promise_due(p.due_on, p.made_on)) as due
    from private.promise p
    where p.state = 'open'
      and not exists (
        select 1 from private.promise_mark m where m.lead_id = p.lead_id and m.promise_key = p.promise_key)
    group by p.lead_id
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
-- api.personas: every persona with its latest statistics and the caller's own counts
-- ---------------------------------------------------------------------------
create function api.personas()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v     private.access_ctx;
  v_out jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'persona');

  with sc as (
    select lp.persona_code, lp.persona_suggested
    from private.lead l
    join private.lead_persona lp on lp.lead_id = l.lead_id
    where private.in_scope(l, v)
  ),
  placed as (
    select sc.persona_code as code, count(*) as n from sc group by sc.persona_code
  ),
  provisional as (
    select sc.persona_suggested as code, count(*) as n
    from sc where sc.persona_code = 'PROV' and sc.persona_suggested is not null
    group by sc.persona_suggested
  )
  select jsonb_build_object(
    'today', private.today_ist(),
    'personas', coalesce((
      select jsonb_agg(jsonb_build_object(
               'pid', p.pid,
               'name', p.name,
               'one_liner', p.one_liner,
               'portrait', p.portrait,
               'tier', p.tier,
               'stats', (
                 select jsonb_build_object('as_of', ps.as_of, 'stats', ps.stats)
                 from app.persona_stat ps
                 where ps.pid = p.pid
                 order by ps.as_of desc
                 limit 1),
               'in_scope', jsonb_build_object(
                 'placed', coalesce((select pl.n from placed pl where pl.code = p.pid), 0),
                 'provisional', coalesce((select pv.n from provisional pv where pv.code = p.pid), 0)))
             order by p.pid)
      from app.persona p), '[]'::jsonb),
    'groups', (
      select jsonb_agg(jsonb_build_object(
               'code', g.code,
               'leads', coalesce((select pl.n from placed pl where pl.code = g.code), 0))
             order by g.ord)
      from (values ('PROV', 1), ('NCP', 2), ('LOG', 3), ('NMP', 4), ('INSUF', 5)) as g (code, ord)))
  into v_out;

  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- api.persona_page: one persona's page
-- ---------------------------------------------------------------------------
-- Example exchanges come from private.objection_exchange, so this is a function and not a plain
-- select: only the exchanges named in the persona's latest approach statistics (at most three per
-- approach), only the advisor's side (reply summary and masked advisor turn) and the outcome, no
-- lead id, call id, exchange id or lead quote, and never from a removed or erased lead.
create function api.persona_page(p_pid text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_p     app.persona%rowtype;
  v_as_of date;
  v_out   jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'persona');

  if p_pid is null or p_pid !~ '^P[0-9]{2}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'pid';
  end if;
  select * into v_p from app.persona p where p.pid = p_pid;
  if not found then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  select max(a.as_of) into v_as_of from app.approach_stat a where a.pid = v_p.pid;

  with sc as (
    select lp.persona_code, lp.persona_suggested
    from private.lead l
    join private.lead_persona lp on lp.lead_id = l.lead_id
    where private.in_scope(l, v)
      and (lp.persona_code = v_p.pid or (lp.persona_code = 'PROV' and lp.persona_suggested = v_p.pid))
  ),
  snippets as (
    select sn.*
    from app.playbook_snippet sn
    where sn.active and sn.approved_at is not null and (sn.pid = v_p.pid or sn.pid is null)
    order by sn.trigger_kind, sn.trigger_code, sn.pid nulls last, sn.snippet_id
    limit 200
  )
  select jsonb_build_object(
    'persona', jsonb_build_object(
      'pid', v_p.pid,
      'name', v_p.name,
      'one_liner', v_p.one_liner,
      'portrait', v_p.portrait,
      'rule', v_p.rule,
      'discovery_questions', v_p.discovery_questions,
      'how_to_sell', v_p.how_to_sell,
      'confirm_by_asking', v_p.confirm_by_asking,
      'mix_up_with', v_p.mix_up_with,
      'mix_up_with_name', (select m.name from app.persona m where m.pid = v_p.mix_up_with),
      'mix_up_note', v_p.mix_up_note,
      'tier', v_p.tier),
    'stats', (
      select jsonb_build_object('as_of', ps.as_of, 'stats', ps.stats)
      from app.persona_stat ps
      where ps.pid = v_p.pid
      order by ps.as_of desc
      limit 1),
    'approaches_as_of', v_as_of,
    'approaches', coalesce((
      select jsonb_agg(jsonb_build_object(
               'objection_theme', a.objection_theme,
               'approach_code', a.approach_code,
               'leads', a.leads,
               'enrolled', a.enrolled,
               'rate', a.rate,
               'rate_low', a.rate_low,
               'rate_high', a.rate_high,
               'gate_passed', a.gate_passed,
               'examples', coalesce((
                 select jsonb_agg(jsonb_build_object(
                          'objection_theme', x.objection_theme,
                          'approach_code', x.approach_code,
                          'advisor_reply_summary', x.advisor_reply_summary,
                          'advisor_turn', x.advisor_turn,
                          'outcome', x.outcome)
                        order by e.n)
                 from unnest(a.example_exchange_ids[1:3]) with ordinality as e (id, n)
                 join private.objection_exchange x on x.exchange_id = e.id
                 join private.lead l on l.lead_id = x.lead_id
                 where l.removed_at is null
                   and not exists (select 1 from private.erasure_suppression es where es.lead_id = x.lead_id)),
                 '[]'::jsonb))
             order by a.objection_theme, a.gate_passed desc, a.rate desc nulls last, a.approach_code)
      from (
        select ast.* from app.approach_stat ast
        where ast.pid = v_p.pid and ast.as_of = v_as_of
        order by ast.objection_theme, ast.approach_code
        limit 300
      ) as a), '[]'::jsonb),
    'snippets', coalesce((
      select jsonb_agg(jsonb_build_object(
               'snippet_id', sn.snippet_id,
               'pid', sn.pid,
               'trigger_kind', sn.trigger_kind,
               'trigger_code', sn.trigger_code,
               'text', sn.text,
               'fact_ids', to_jsonb(sn.fact_ids),
               'evidence_n', sn.evidence_n,
               'evidence_enrolled', sn.evidence_enrolled,
               'version', sn.version,
               'approved_at', sn.approved_at)
             order by sn.trigger_kind, sn.trigger_code, sn.pid nulls last, sn.snippet_id)
      from snippets sn), '[]'::jsonb),
    'facts', coalesce((
      select jsonb_agg(jsonb_build_object(
               'fact_id', f.fact_id, 'topic', f.topic, 'text', f.text, 'value', f.value, 'version', f.version)
             order by f.topic, f.fact_id)
      from app.program_fact f
      where f.approved_at is not null and f.valid_from <= now() and (f.valid_to is null or f.valid_to > now())
        and f.fact_id in (select unnest(sn.fact_ids) from snippets sn)), '[]'::jsonb),
    'in_scope', jsonb_build_object(
      'placed', (select count(*) from sc where sc.persona_code = v_p.pid),
      'provisional', (select count(*) from sc where sc.persona_code = 'PROV')))
  into v_out;

  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- Program facts (admin and leadership). A fact is a draft until approved; an approved fact is
-- never edited in place: saving it creates the next version as a draft. Approving a draft makes
-- it the current fact of its topic and retires the topic's previous current fact.
-- State: draft (approved_at null), current, scheduled (approved, valid_from in the future),
-- retired (valid_to passed).
-- ---------------------------------------------------------------------------
create function api.admin_list_program_facts(p_topic text default null, p_include_retired boolean default false)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v     private.access_ctx;
  v_out jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin', 'leadership']);

  if p_topic is not null and p_topic !~ '^[a-z][a-z0-9_]{0,62}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'topic';
  end if;

  select coalesce(jsonb_agg(jsonb_build_object(
           'fact_id', x.fact_id, 'topic', x.topic, 'text', x.text, 'value', x.value,
           'valid_from', x.valid_from, 'valid_to', x.valid_to,
           'approved_by', x.approved_by, 'approved_at', x.approved_at, 'version', x.version,
           'state', x.state)
         order by x.topic, x.version desc, x.fact_id desc), '[]'::jsonb)
  into v_out
  from (
    select f.*,
           case
             when f.approved_at is null then 'draft'
             when f.valid_to is not null and f.valid_to <= now() then 'retired'
             when f.valid_from > now() then 'scheduled'
             else 'current'
           end as state
    from app.program_fact f
    where (p_topic is null or f.topic = p_topic)
      and (coalesce(p_include_retired, false) or f.valid_to is null or f.valid_to > now())
    order by f.topic, f.version desc, f.fact_id desc
    limit 1000
  ) as x;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_list_program_facts', 'topic', p_topic), jsonb_array_length(v_out));
  return v_out;
end
$$;

create function api.admin_save_program_fact(
  p_topic text,
  p_text text,
  p_value jsonb default null,
  p_fact_id bigint default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_text  text;
  v_row   app.program_fact%rowtype;
  v_id    bigint;
  v_ver   integer;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin', 'leadership']);
  perform private.require_writable();

  if p_topic is null or p_topic !~ '^[a-z][a-z0-9_]{0,62}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'topic';
  end if;
  v_text := btrim(p_text);
  if v_text is null or length(v_text) < 1 or length(v_text) > 4000 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'text';
  end if;
  if p_value is not null and length(p_value::text) > 4000 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'value';
  end if;

  if p_fact_id is not null then
    select * into v_row from app.program_fact f where f.fact_id = p_fact_id for update;
    if not found then
      raise exception 'not_found' using errcode = 'P0002';
    end if;
  end if;

  if p_fact_id is not null and v_row.approved_at is null then
    -- a draft is edited in place
    update app.program_fact f
    set topic = p_topic, text = v_text, value = p_value
    where f.fact_id = v_row.fact_id;
    v_id := v_row.fact_id;
    v_ver := v_row.version;
  else
    if p_fact_id is not null and v_row.topic <> p_topic then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'topic of an approved fact cannot change';
    end if;
    select coalesce(max(f.version), 0) + 1 into v_ver from app.program_fact f where f.topic = p_topic;
    insert into app.program_fact (topic, text, value, valid_from, version)
    values (p_topic, v_text, p_value, now(), v_ver)
    returning fact_id into v_id;
  end if;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_save_program_fact', 'fact_id', v_id, 'topic', p_topic, 'version', v_ver), 1);
  return jsonb_build_object('ok', true, 'fact_id', v_id, 'topic', p_topic, 'version', v_ver, 'state', 'draft');
end
$$;

-- p_action: approve (a draft), retire (a current or scheduled fact), delete (a draft).
create function api.admin_set_program_fact_state(p_fact_id bigint, p_action text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_row   app.program_fact%rowtype;
  v_state text;
  v_n     integer;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin', 'leadership']);
  perform private.require_writable();

  if p_fact_id is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'fact_id';
  end if;
  if p_action is null or p_action not in ('approve', 'retire', 'delete') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'action';
  end if;

  select * into v_row from app.program_fact f where f.fact_id = p_fact_id for update;
  if not found then
    raise exception 'not_found' using errcode = 'P0002';
  end if;
  v_state := case
               when v_row.approved_at is null then 'draft'
               when v_row.valid_to is not null and v_row.valid_to <= now() then 'retired'
               else 'current'
             end;
  v_n := 0;

  if p_action = 'approve' then
    if v_state <> 'draft' then
      raise exception 'invalid_state' using errcode = '55000';
    end if;
    update app.program_fact f
    set valid_to = now()
    where f.topic = v_row.topic and f.fact_id <> v_row.fact_id and f.approved_at is not null
      and f.valid_from < now() and (f.valid_to is null or f.valid_to > now());
    get diagnostics v_n = row_count;
    update app.program_fact f
    set approved_by = v.email, approved_at = now(), valid_from = now(), valid_to = null
    where f.fact_id = v_row.fact_id;
    v_state := 'current';
  elsif p_action = 'retire' then
    if v_state <> 'current' then
      raise exception 'invalid_state' using errcode = '55000';
    end if;
    update app.program_fact f
    set valid_to = greatest(now(), f.valid_from + interval '1 microsecond')
    where f.fact_id = v_row.fact_id;
    v_state := 'retired';
  else
    if v_state <> 'draft' then
      raise exception 'invalid_state' using errcode = '55000';
    end if;
    delete from app.program_fact f where f.fact_id = v_row.fact_id;
    v_state := 'deleted';
  end if;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_set_program_fact_state', 'fact_id', v_row.fact_id, 'action', p_action), 1);
  return jsonb_build_object('ok', true, 'fact_id', v_row.fact_id, 'state', v_state, 'retired_previous', v_n);
end
$$;

-- ---------------------------------------------------------------------------
-- Playbook snippets (admin and leadership). Same life cycle as program facts: a draft until
-- approved; approving activates it and deactivates the active snippet with the same
-- (pid, trigger_kind, trigger_code); an approved snippet is never edited in place.
-- State: draft (approved_at null), active, retired (approved, not active).
-- ---------------------------------------------------------------------------
create function api.admin_list_playbook_snippets(p_pid text default null, p_include_retired boolean default false)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v     private.access_ctx;
  v_out jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin', 'leadership']);

  if p_pid is not null and p_pid !~ '^P[0-9]{2}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'pid';
  end if;

  select coalesce(jsonb_agg(jsonb_build_object(
           'snippet_id', x.snippet_id, 'pid', x.pid, 'trigger_kind', x.trigger_kind,
           'trigger_code', x.trigger_code, 'text', x.text, 'fact_ids', to_jsonb(x.fact_ids),
           'evidence_exchange_ids', to_jsonb(x.evidence_exchange_ids),
           'evidence_n', x.evidence_n, 'evidence_enrolled', x.evidence_enrolled,
           'approved_by', x.approved_by, 'approved_at', x.approved_at, 'version', x.version,
           'active', x.active, 'state', x.state)
         order by x.pid nulls first, x.trigger_kind, x.trigger_code, x.version desc, x.snippet_id desc),
         '[]'::jsonb)
  into v_out
  from (
    select sn.*,
           case when sn.approved_at is null then 'draft' when sn.active then 'active' else 'retired' end as state
    from app.playbook_snippet sn
    where (p_pid is null or sn.pid = p_pid)
      and (coalesce(p_include_retired, false) or sn.approved_at is null or sn.active)
    order by sn.pid nulls first, sn.trigger_kind, sn.trigger_code, sn.version desc, sn.snippet_id desc
    limit 1000
  ) as x;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_list_playbook_snippets', 'pid', p_pid), jsonb_array_length(v_out));
  return v_out;
end
$$;

create function api.admin_save_playbook_snippet(
  p_pid text,
  p_trigger_kind text,
  p_trigger_code text,
  p_text text,
  p_fact_ids bigint[] default '{}',
  p_evidence_exchange_ids text[] default '{}',
  p_snippet_id bigint default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_text   text;
  v_facts  bigint[];
  v_ev     text[];
  v_n      integer;
  v_enr    integer;
  v_row    app.playbook_snippet%rowtype;
  v_id     bigint;
  v_ver    integer;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin', 'leadership']);
  perform private.require_writable();

  if p_pid is not null and (p_pid !~ '^P[0-9]{2}$' or not exists (select 1 from app.persona p where p.pid = p_pid)) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'pid';
  end if;
  if p_trigger_kind is null or p_trigger_kind not in ('pain', 'objection', 'motivation') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'trigger_kind';
  end if;
  if p_trigger_code is null or p_trigger_code !~ '^[A-Z][A-Z0-9_]{1,31}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'trigger_code';
  end if;
  v_text := btrim(p_text);
  if v_text is null or length(v_text) < 1 or length(v_text) > 4000 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'text';
  end if;

  v_facts := coalesce(p_fact_ids, '{}'::bigint[]);
  if cardinality(v_facts) > 20 or array_position(v_facts, null) is not null
     or exists (select 1 from unnest(v_facts) as f (id)
                where not exists (select 1 from app.program_fact pf where pf.fact_id = f.id)) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'fact_ids';
  end if;
  select coalesce(array_agg(distinct f.id order by f.id), '{}'::bigint[]) into v_facts from unnest(v_facts) as f (id);

  v_ev := coalesce(p_evidence_exchange_ids, '{}'::text[]);
  if cardinality(v_ev) > 50
     or exists (select 1 from unnest(v_ev) as e (id) where e.id is null or e.id !~ '^[A-Za-z0-9_.:-]{1,120}$')
     or exists (select 1 from unnest(v_ev) as e (id)
                where not exists (
                  select 1 from private.objection_exchange x
                  join private.lead l on l.lead_id = x.lead_id
                  where x.exchange_id = e.id and l.removed_at is null)) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'evidence_exchange_ids';
  end if;
  select coalesce(array_agg(distinct e.id order by e.id), '{}'::text[]) into v_ev from unnest(v_ev) as e (id);
  select count(*), count(*) filter (where x.lead_enrolled) into v_n, v_enr
  from private.objection_exchange x where x.exchange_id = any (v_ev);

  if p_snippet_id is not null then
    select * into v_row from app.playbook_snippet sn where sn.snippet_id = p_snippet_id for update;
    if not found then
      raise exception 'not_found' using errcode = 'P0002';
    end if;
  end if;

  if p_snippet_id is not null and v_row.approved_at is null then
    update app.playbook_snippet sn
    set pid = p_pid, trigger_kind = p_trigger_kind, trigger_code = p_trigger_code, text = v_text,
        fact_ids = v_facts, evidence_exchange_ids = v_ev, evidence_n = v_n, evidence_enrolled = v_enr
    where sn.snippet_id = v_row.snippet_id;
    v_id := v_row.snippet_id;
    v_ver := v_row.version;
  else
    if p_snippet_id is not null
       and (v_row.pid is distinct from p_pid or v_row.trigger_kind <> p_trigger_kind
            or v_row.trigger_code <> p_trigger_code) then
      raise exception 'invalid_argument' using errcode = '22023',
        detail = 'persona and trigger of an approved snippet cannot change';
    end if;
    select coalesce(max(sn.version), 0) + 1 into v_ver
    from app.playbook_snippet sn
    where sn.pid is not distinct from p_pid and sn.trigger_kind = p_trigger_kind and sn.trigger_code = p_trigger_code;
    insert into app.playbook_snippet
      (pid, trigger_kind, trigger_code, text, fact_ids, evidence_exchange_ids, evidence_n, evidence_enrolled,
       version, active)
    values (p_pid, p_trigger_kind, p_trigger_code, v_text, v_facts, v_ev, v_n, v_enr, v_ver, false)
    returning snippet_id into v_id;
  end if;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_save_playbook_snippet', 'snippet_id', v_id, 'version', v_ver), 1);
  return jsonb_build_object('ok', true, 'snippet_id', v_id, 'version', v_ver, 'state', 'draft',
                            'evidence_n', v_n, 'evidence_enrolled', v_enr);
end
$$;

-- p_action: approve (a draft; every fact it cites must be current), retire (an active snippet),
-- delete (a draft).
create function api.admin_set_playbook_snippet_state(p_snippet_id bigint, p_action text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_row   app.playbook_snippet%rowtype;
  v_state text;
  v_n     integer;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin', 'leadership']);
  perform private.require_writable();

  if p_snippet_id is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'snippet_id';
  end if;
  if p_action is null or p_action not in ('approve', 'retire', 'delete') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'action';
  end if;

  select * into v_row from app.playbook_snippet sn where sn.snippet_id = p_snippet_id for update;
  if not found then
    raise exception 'not_found' using errcode = 'P0002';
  end if;
  v_state := case when v_row.approved_at is null then 'draft' when v_row.active then 'active' else 'retired' end;
  v_n := 0;

  if p_action = 'approve' then
    if v_state <> 'draft' then
      raise exception 'invalid_state' using errcode = '55000';
    end if;
    if exists (
      select 1 from unnest(v_row.fact_ids) as f (id)
      where not exists (
        select 1 from app.program_fact pf
        where pf.fact_id = f.id and pf.approved_at is not null and pf.valid_from <= now()
          and (pf.valid_to is null or pf.valid_to > now()))
    ) then
      raise exception 'invalid_state' using errcode = '55000', detail = 'a cited fact is not current';
    end if;
    update app.playbook_snippet sn
    set active = false
    where sn.active and sn.snippet_id <> v_row.snippet_id
      and sn.pid is not distinct from v_row.pid and sn.trigger_kind = v_row.trigger_kind
      and sn.trigger_code = v_row.trigger_code;
    get diagnostics v_n = row_count;
    update app.playbook_snippet sn
    set approved_by = v.email, approved_at = now(), active = true
    where sn.snippet_id = v_row.snippet_id;
    v_state := 'active';
  elsif p_action = 'retire' then
    if v_state <> 'active' then
      raise exception 'invalid_state' using errcode = '55000';
    end if;
    update app.playbook_snippet sn set active = false where sn.snippet_id = v_row.snippet_id;
    v_state := 'retired';
  else
    if v_state <> 'draft' then
      raise exception 'invalid_state' using errcode = '55000';
    end if;
    delete from app.playbook_snippet sn where sn.snippet_id = v_row.snippet_id;
    v_state := 'deleted';
  end if;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_set_playbook_snippet_state', 'snippet_id', v_row.snippet_id,
                       'action', p_action), 1);
  return jsonb_build_object('ok', true, 'snippet_id', v_row.snippet_id, 'state', v_state,
                            'deactivated_previous', v_n);
end
$$;

-- ---------------------------------------------------------------------------
-- api.admin_access_log: the audit log, newest first (admin and leadership, design 9)
-- ---------------------------------------------------------------------------
-- p_email: the signed-in account (app_user email); p_from and p_to: IST dates, inclusive;
-- p_action: one access_log action. Keyset paged on (at, id); p_size 1 to 100, default 50.
create function api.admin_access_log(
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
     ('list', 'search', 'open_lead', 'lead_activity', 'call_card', 'mark_promise', 'export', 'signin', 'admin') then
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

-- ---------------------------------------------------------------------------
-- api.admin_list_users: accounts that have signed in (for Disable), 100 a page by email
-- ---------------------------------------------------------------------------
create function api.admin_list_users(p_q text default null, p_cursor text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_q      text;
  v_like   text;
  v_cursor jsonb;
  v_e      text;
  v_rows   jsonb;
  v_count  integer;
  v_last   jsonb;
  v_more   boolean;
  v_next   text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);

  v_q := btrim(p_q);
  if p_q is not null and (length(v_q) < 1 or length(v_q) > 100) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'q';
  end if;
  if v_q is not null then
    v_like := '%' || replace(replace(replace(v_q, '\', '\\'), '%', '\%'), '_', '\_') || '%';
  end if;

  v_cursor := private.decode_cursor(p_cursor, 'users');
  if v_cursor is not null then
    if jsonb_typeof(v_cursor -> 'e') is distinct from 'string' or length(v_cursor ->> 'e') > 254 then
      raise exception 'invalid_cursor' using errcode = '22023';
    end if;
    v_e := v_cursor ->> 'e';
  end if;

  select
    coalesce(jsonb_agg(x.j order by x.rn) filter (where x.rn <= 100), '[]'::jsonb),
    count(*) filter (where x.rn <= 100),
    (array_agg(x.k order by x.rn desc) filter (where x.rn <= 100))[1],
    coalesce(bool_or(x.rn > 100), false)
  into v_rows, v_count, v_last, v_more
  from (
    select
      row_number() over (order by u.email) as rn,
      jsonb_build_object('kind', 'users', 'e', u.email) as k,
      jsonb_build_object(
        'user_id', u.user_id,
        'email', u.email,
        'person_id', u.person_id,
        'name', pe.name,
        'role_at_signin', u.app_role,
        'role_now', (private.resolve_role(u.email)).app_role,
        'resolved_from', u.resolved_from,
        'resolved_at', u.resolved_at,
        'disabled', u.disabled_by_admin,
        'disabled_at', u.disabled_at,
        'created_at', u.created_at,
        'last_active_at', (select max(a.at) from private.access_log a where a.user_id = u.user_id)) as j
    from (
      select au.*
      from private.app_user au
      left join private.person ap on ap.person_id = au.person_id
      where (v_like is null or au.email ilike v_like or ap.name ilike v_like)
        and (v_e is null or au.email > v_e)
      order by au.email
      limit 101
    ) as u
    left join private.person pe on pe.person_id = u.person_id
  ) as x;

  if v_more then
    v_next := private.encode_cursor(v_last);
  end if;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_list_users', 'q', v_q, 'page', p_cursor is not null), v_count);
  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next);
end
$$;

-- ---------------------------------------------------------------------------
-- api.admin_list_people: people in HR with their role, manager, pod and lead count (owners and
-- roles table, and the person picker of admin_add_owner_alias), 100 a page by name
-- ---------------------------------------------------------------------------
create function api.admin_list_people(p_q text default null, p_cursor text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_q      text;
  v_like   text;
  v_cursor jsonb;
  v_n      text;
  v_i      bigint;
  v_rows   jsonb;
  v_count  integer;
  v_last   jsonb;
  v_more   boolean;
  v_next   text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);

  v_q := btrim(p_q);
  if p_q is not null and (length(v_q) < 1 or length(v_q) > 100) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'q';
  end if;
  if v_q is not null then
    v_like := '%' || replace(replace(replace(v_q, '\', '\\'), '%', '\%'), '_', '\_') || '%';
  end if;

  v_cursor := private.decode_cursor(p_cursor, 'people');
  if v_cursor is not null then
    if jsonb_typeof(v_cursor -> 'n') is distinct from 'string' or jsonb_typeof(v_cursor -> 'i') is distinct from 'number'
       or (v_cursor ->> 'i') !~ '^[0-9]{1,18}$' or length(v_cursor ->> 'n') > 200 then
      raise exception 'invalid_cursor' using errcode = '22023';
    end if;
    v_n := v_cursor ->> 'n';
    v_i := (v_cursor ->> 'i')::bigint;
  end if;

  select
    coalesce(jsonb_agg(x.j order by x.rn) filter (where x.rn <= 100), '[]'::jsonb),
    count(*) filter (where x.rn <= 100),
    (array_agg(x.k order by x.rn desc) filter (where x.rn <= 100))[1],
    coalesce(bool_or(x.rn > 100), false)
  into v_rows, v_count, v_last, v_more
  from (
    select
      row_number() over (order by p.name, p.person_id) as rn,
      jsonb_build_object('kind', 'people', 'n', p.name, 'i', p.person_id) as k,
      jsonb_build_object(
        'person_id', p.person_id,
        'name', p.name,
        'email', p.email,
        'level', p.level,
        'role_hr', p.role_hr,
        'role', (private.resolve_role(p.email)).app_role,
        'pod', p.pod,
        'manager_email', p.manager_email,
        'manager_name', (select m.name from private.person m where m.email = p.manager_email),
        'is_active', p.is_active,
        'hr_synced_at', p.hr_synced_at,
        'leads', (select count(*) from private.lead l where l.owner_person_id = p.person_id and l.removed_at is null),
        'signed_in', exists (select 1 from private.app_user u where u.person_id = p.person_id or u.email = p.email),
        'disabled', coalesce((select bool_or(u.disabled_by_admin) from private.app_user u
                              where u.person_id = p.person_id or u.email = p.email), false)) as j
    from (
      select pp.*
      from private.person pp
      where (v_like is null or pp.name ilike v_like or pp.email ilike v_like)
        and (v_cursor is null or (pp.name, pp.person_id) > (v_n, v_i))
      order by pp.name, pp.person_id
      limit 101
    ) as p
  ) as x;

  if v_more then
    v_next := private.encode_cursor(v_last);
  end if;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_list_people', 'q', v_q, 'page', p_cursor is not null), v_count);
  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next);
end
$$;

-- ---------------------------------------------------------------------------
-- api.admin_list_work_days: days that differ from Monday to Friday, or carry a note
-- ---------------------------------------------------------------------------
create function api.admin_list_work_days(p_from date default null, p_to date default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v      private.access_ctx;
  v_from date;
  v_to   date;
  v_out  jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);

  v_from := coalesce(p_from, private.today_ist() - 30);
  v_to := coalesce(p_to, private.today_ist() + 365);
  if v_from < date '2020-01-01' or v_to > date '2040-12-31' or v_to < v_from or v_to - v_from > 1100 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'dates';
  end if;

  select jsonb_build_object(
    'from', v_from,
    'to', v_to,
    'days', coalesce(jsonb_agg(jsonb_build_object(
              'day', c.day,
              'is_working_day', c.is_working_day,
              'weekday_default', extract(isodow from c.day) < 6,
              'note', c.note) order by c.day), '[]'::jsonb))
  into v_out
  from private.work_calendar c
  where c.day between v_from and v_to
    and (c.is_working_day <> (extract(isodow from c.day) < 6) or c.note is not null);

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_list_work_days', 'from', v_from, 'to', v_to),
    jsonb_array_length(v_out -> 'days'));
  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- api.admin_ops_status: the Ops page (design 4.7, 7.9, 7.12, 9)
-- ---------------------------------------------------------------------------
create function api.admin_ops_status()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_today  date;
  v_flag   jsonb;
  v_until  timestamptz;
  v_paused boolean;
  v_out    jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);

  v_today := private.today_ist();

  -- The pause flag as the worker reads it: a timestamp string pauses until then; any other
  -- value that is set (not missing, not JSON null) pauses with no end.
  select f.value into v_flag from private.app_flag f where f.name = 'codex_paused_until';
  if v_flag is not null and jsonb_typeof(v_flag) = 'string' then
    begin
      v_until := (v_flag #>> '{}')::timestamptz;
    exception when others then
      v_until := null;
    end;
  end if;
  v_paused := v_flag is not null and jsonb_typeof(v_flag) <> 'null' and (v_until is null or v_until > now());

  select jsonb_build_object(
    'server_time', now(),
    'today', v_today,
    'lanes', (
      select jsonb_agg(jsonb_build_object(
               'lane', ln.lane,
               'last_ok_at', ok.finished_at,
               'age_minutes', round(extract(epoch from (now() - ok.finished_at)) / 60),
               'last_status', lr.status,
               'last_started_at', lr.started_at,
               'last_finished_at', lr.finished_at,
               'running', exists (select 1 from private.sync_run r where r.lane = ln.lane and r.status = 'running'))
             order by ln.ord)
      from (values ('facts', 1), ('analysis', 2), ('housekeeping', 3)) as ln (lane, ord)
      left join lateral (
        select max(r.finished_at) as finished_at from private.sync_run r where r.lane = ln.lane and r.status = 'ok'
      ) as ok on true
      left join lateral (
        select r.status, r.started_at, r.finished_at from private.sync_run r
        where r.lane = ln.lane order by r.started_at desc, r.run_id desc limit 1
      ) as lr on true),
    'runs', coalesce((
      select jsonb_agg(jsonb_build_object(
               'run_id', r.run_id, 'lane', r.lane, 'started_at', r.started_at, 'finished_at', r.finished_at,
               'status', r.status, 'rows', r.rows, 'error', left(r.error, 500),
               'duration_s', round(extract(epoch from (coalesce(r.finished_at, now()) - r.started_at))))
             order by r.started_at desc, r.run_id desc)
      from (
        select sr.* from private.sync_run sr order by sr.started_at desc, sr.run_id desc limit 30
      ) as r), '[]'::jsonb),
    'sync_state', coalesce((
      select jsonb_agg(jsonb_build_object(
               'lane', s.lane, 'source', s.source, 'watermark', s.watermark, 'updated_at', s.updated_at,
               'age_minutes', round(extract(epoch from (now() - s.updated_at)) / 60), 'detail', s.detail)
             order by s.lane, s.source)
      from (select ss.* from private.sync_state ss order by ss.lane, ss.source limit 100) as s), '[]'::jsonb),
    'model', jsonb_build_object(
      'paused', v_paused,
      'paused_until', v_until,
      'health', (
        select jsonb_build_object('last_ok_at', s.watermark, 'updated_at', s.updated_at, 'detail', s.detail)
        from private.sync_state s where s.lane = 'analysis' and s.source = 'codex_health')),
    'queue', (
      select jsonb_build_object(
        'by_state', jsonb_build_object(
          'queued', count(*) filter (where j.state = 'queued'),
          'running', count(*) filter (where j.state = 'running'),
          'delayed', count(*) filter (where j.state = 'delayed'),
          'done', count(*) filter (where j.state = 'done'),
          'failed', count(*) filter (where j.state = 'failed'),
          'skipped', count(*) filter (where j.state = 'skipped')),
        'by_priority_waiting', jsonb_build_object(
          '1', count(*) filter (where j.state in ('queued', 'delayed') and j.priority = 1),
          '2', count(*) filter (where j.state in ('queued', 'delayed') and j.priority = 2),
          '3', count(*) filter (where j.state in ('queued', 'delayed') and j.priority = 3)),
        'oldest_waiting_at', min(j.created_at) filter (where j.state in ('queued', 'delayed')),
        'waiting_over_2h', count(*) filter (
          where j.state in ('queued', 'delayed', 'running') and j.created_at < now() - interval '2 hours'),
        'done_last_24h', count(*) filter (where j.state = 'done' and j.finished_at >= now() - interval '24 hours'),
        'failed_last_24h', count(*) filter (where j.state = 'failed' and j.finished_at >= now() - interval '24 hours'))
      from private.analysis_job j),
    'failed_jobs', coalesce((
      select jsonb_agg(jsonb_build_object(
               'call_id', j.call_id, 'transcript_id', j.transcript_id, 'lead_id', j.lead_id,
               'attempts', j.attempts, 'last_error', left(j.last_error, 300),
               'created_at', j.created_at, 'finished_at', j.finished_at)
             order by j.finished_at desc nulls last, j.call_id)
      from (
        select aj.* from private.analysis_job aj
        where aj.state = 'failed'
        order by aj.finished_at desc nulls last, aj.call_id
        limit 20
      ) as j), '[]'::jsonb),
    'transcripts', jsonb_build_object(
      'by_state', (
        select jsonb_build_object(
          'job_created', count(*) filter (where t.state = 'job_created'),
          'pending_lead', count(*) filter (where t.state = 'pending_lead'),
          'waiting_qualification', count(*) filter (where t.state = 'waiting_qualification'),
          'not_eligible', count(*) filter (where t.state = 'not_eligible'),
          'closed', count(*) filter (where t.state = 'closed'))
        from private.transcript_seen t),
      'seen_last_24h', (
        select count(*) from private.transcript_seen t where t.first_seen_at >= now() - interval '24 hours'),
      'closed_last_24h', coalesce((
        select jsonb_agg(jsonb_build_object('reason', x.reason, 'n', x.n) order by x.n desc, x.reason nulls last)
        from (
          select t.reason, count(*) as n
          from private.transcript_seen t
          where t.state in ('closed', 'not_eligible') and t.closed_at >= now() - interval '24 hours'
          group by t.reason
          order by count(*) desc, t.reason nulls last
          limit 20
        ) as x), '[]'::jsonb)),
    'calls', (
      select jsonb_build_object(
        'logged', count(*) filter (where c.analysis_state = 'logged'),
        'waiting_transcript', count(*) filter (where c.analysis_state = 'waiting_transcript'),
        'analysing', count(*) filter (where c.analysis_state = 'analysing'),
        'ready', count(*) filter (where c.analysis_state = 'ready'),
        'no_transcript', count(*) filter (where c.analysis_state = 'no_transcript'),
        'not_eligible', count(*) filter (where c.analysis_state = 'not_eligible'),
        'failed', count(*) filter (where c.analysis_state = 'failed'))
      from private.call c),
    'daily', (
      select jsonb_agg(jsonb_build_object(
               'day', d.day,
               'analysed', (
                 select count(*) from private.analysis_job j
                 where j.state = 'done' and (j.finished_at at time zone 'Asia/Kolkata')::date = d.day),
               'median_minutes', (
                 select round((percentile_cont(0.5) within group (
                          order by extract(epoch from (j.finished_at - t.first_seen_at)) / 60))::numeric, 1)
                 from private.analysis_job j
                 join private.transcript_seen t on t.call_id = j.call_id and t.transcript_id = j.transcript_id
                 where j.state = 'done' and (j.finished_at at time zone 'Asia/Kolkata')::date = d.day),
               'p90_minutes', (
                 select round((percentile_cont(0.9) within group (
                          order by extract(epoch from (j.finished_at - t.first_seen_at)) / 60))::numeric, 1)
                 from private.analysis_job j
                 join private.transcript_seen t on t.call_id = j.call_id and t.transcript_id = j.transcript_id
                 where j.state = 'done' and (j.finished_at at time zone 'Asia/Kolkata')::date = d.day),
               'quote_pass_rate', (
                 select round(avg((ca.checks ->> 'quote_pass_rate')::numeric), 4)
                 from private.call_analysis ca
                 where jsonb_typeof(ca.checks -> 'quote_pass_rate') = 'number'
                   and (ca.created_at at time zone 'Asia/Kolkata')::date = d.day))
             order by d.day desc)
      from (select g.d::date as day from generate_series((v_today - 6)::timestamp, v_today::timestamp, interval '1 day') as g (d)) as d))
  into v_out;

  perform private.log_access(v, 'admin', null, jsonb_build_object('fn', 'admin_ops_status'), 1);
  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- api.admin_resume_queue: "Resume queue" on the Ops page (design 7.9). Clears the model pause
-- and puts delayed jobs back in the queue, as the worker does when a probe succeeds.
-- ---------------------------------------------------------------------------
create function api.admin_resume_queue()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v      private.access_ctx;
  v_was  jsonb;
  v_n    integer;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);
  perform private.require_writable();

  select f.value into v_was from private.app_flag f where f.name = 'codex_paused_until' for update;

  insert into private.app_flag as f (name, value, updated_at)
  values ('codex_paused_until', 'null'::jsonb, now())
  on conflict (name) do update set value = excluded.value, updated_at = excluded.updated_at;

  update private.analysis_job j
  set state = 'queued', next_attempt_at = now()
  where j.state = 'delayed';
  get diagnostics v_n = row_count;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_resume_queue', 'was_paused_until', v_was, 'released', v_n), v_n);
  return jsonb_build_object('ok', true, 'was_paused_until', v_was, 'released', v_n);
end
$$;

-- ---------------------------------------------------------------------------
-- api.open_lead, version 2: as in 20261202000400, plus each item's detail (speaker, answered,
-- outcome and similar small facts, no free text) and the lead's objection exchanges.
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
    'activity', private.activity_page(v_lead.lead_id, null))
  into v_out;

  perform private.log_access(v, 'open_lead', v_lead.lead_id, null, 1);

  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- The story across calls stays out of search
-- ---------------------------------------------------------------------------
-- lead_insight.card.story (owner decision, 2 December 2026) is a model-written narrative shown on
-- the lead page only. The generated search column indexed every string in the card, so the story
-- would have become searchable through api.search_leads. It is rebuilt from the card without the
-- story key. A generated column's expression cannot be changed in place before Postgres 17, so the
-- column is dropped and added again, which moves it to the end of the table; worker.lead_insight
-- (a select * view) is recreated to match and keeps the grants of 20261202000600.
drop view worker.lead_insight;
alter table private.lead_insight drop column search_tsv;
alter table private.lead_insight add column search_tsv tsvector generated always as
  (jsonb_to_tsvector('simple'::regconfig, card - 'story', '["string"]'::jsonb)) stored;
create index lead_insight_search_tsv_idx on private.lead_insight using gin (search_tsv);
create view worker.lead_insight as select * from private.lead_insight;
revoke all on worker.lead_insight from public, anon, authenticated, service_role;
grant select, insert, update, delete on worker.lead_insight to hub_worker;

-- ---------------------------------------------------------------------------
-- Grants
-- ---------------------------------------------------------------------------

revoke execute on all functions in schema api from public, anon, service_role;
grant execute on all functions in schema api to authenticated;

reset role;
