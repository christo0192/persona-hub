-- Discovery call done on Home: api.home_breakdown gives every by_owner and by_pod row a count
-- dcd, the leads in that row whose status bucket is dcd (Discovery call done).
--
-- The count has exactly the base of the neighbouring counts (leads, my_leads, ...): the caller's
-- leads in scope (private.in_scope: not removed, and for an advisor or a manager the leads they own
-- or manage), grouped by the lead's pod (by_pod) or owner (by_owner), whatever the lead's stage,
-- enrolment or persona. So for a row with a pod or a matched owner, dcd equals the total of
-- api.list_leads for the same caller with buckets ["dcd"] and that row's pod or pa (the no-pod and
-- unmatched-owner rows have no such filter). It is one more filtered count in the same single pass
-- over the leads (no further scan). Every other key and its value are as before.
--
-- Changed API: api.home_breakdown (text of 20261215002200_pod_teams.sql plus the dcd count).
-- Same signature, owner, security definer, search_path, volatility and grants (create or replace).
-- api.home_counts already returns by_bucket.dcd for the caller's whole scope, so it is unchanged.
-- No table, index or grant changes.

set role hub_api;

-- ---------------------------------------------------------------------------
-- api.home_breakdown: as in 20261215002200, plus dcd on every by_owner and by_pod row
-- ---------------------------------------------------------------------------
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
    select l.status_bucket, l.lead_status, l.owner_person_id, l.pod, l.n_attempts,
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
  ),
  -- The one pass over the leads in scope: a row per group of each grouping set, tagged with its
  -- set. The per-owner counts are only read from the (pod, owner) groups.
  g as (
    select case when grouping(s.persona_code) = 0 then 'persona'
                when grouping(s.lead_status) = 0 then 'status'
                else 'owner'
           end as gset,
           s.persona_code, s.status_bucket, s.lead_status, s.pod, s.owner_person_id,
           count(*) as leads,
           count(*) filter (where s.is_my) as my_leads,
           count(*) filter (where s.status_bucket = 'dcd') as dcd,
           count(*) filter (where s.is_today) as calls_today,
           count(*) filter (where s.is_due) as promises_due,
           count(*) filter (where s.is_quiet) as going_quiet,
           count(*) filter (where s.is_rte) as ready_to_enrol,
           count(*) filter (where s.is_enrolled) as enrolled,
           count(*) filter (where s.is_enrolled_month) as enrolled_month,
           coalesce(sum(s.n_attempts), 0) as calls
    from s
    group by grouping sets ((s.persona_code), (s.status_bucket, s.lead_status), (s.pod, s.owner_person_id))
  ),
  pod_owner as (
    select g.pod, g.owner_person_id, g.leads, g.my_leads, g.dcd, g.calls_today, g.promises_due,
           g.going_quiet, g.ready_to_enrol, g.enrolled, g.enrolled_month, g.calls
    from g where g.gset = 'owner'
  )
  select jsonb_build_object(
    'today', v_today,
    'month_start', v_month,
    'persona_mix', coalesce((
      select jsonb_agg(jsonb_build_object('code', x.persona_code, 'leads', x.n)
                       order by x.n desc, x.persona_code nulls last)
      from (select g.persona_code, g.leads as n from g where g.gset = 'persona') as x), '[]'::jsonb),
    'top_objections', coalesce((
      select jsonb_agg(jsonb_build_object('theme', x.category, 'leads', x.n) order by x.n desc, x.category)
      from (
        select i.category, count(distinct i.lead_id) as n
        from private.lead_item i
        join private.lead l on l.lead_id = i.lead_id
        where private.in_scope(l, v)
          -- only repeats what in_scope requires of an advisor or a manager, so their leads can be
          -- found through the owner and manager indexes instead of reading every lead again
          and (v.app_role in ('leadership', 'admin')
               or l.owner_person_id = v.person_id or l.manager_person_id = v.person_id)
          and i.kind = 'objection' and i.source <> 'advisor_turn' and i.category is not null
        group by i.category
        order by count(distinct i.lead_id) desc, i.category
        limit 10
      ) as x), '[]'::jsonb),
    'by_status', coalesce((
      select jsonb_agg(jsonb_build_object('bucket', x.status_bucket, 'status', x.lead_status, 'leads', x.n)
                       order by x.n desc, x.status_bucket, x.lead_status nulls last)
      from (
        select g.status_bucket, g.lead_status, g.leads as n
        from g
        where g.gset = 'status'
        order by g.leads desc, g.status_bucket, g.lead_status nulls last
        limit 200
      ) as x), '[]'::jsonb),
    'by_owner', case when v.app_role <> 'pa' then coalesce((
      select jsonb_agg(jsonb_build_object(
               'person_id', x.owner_person_id, 'name', pe.name, 'pod', coalesce(pe.team_pod, pe.pod),
               'leads', x.leads, 'my_leads', x.my_leads, 'dcd', x.dcd, 'calls_today', x.calls_today,
               'promises_due', x.promises_due, 'going_quiet', x.going_quiet,
               'ready_to_enrol', x.ready_to_enrol, 'enrolled', x.enrolled,
               'enrolled_this_month', x.enrolled_month, 'calls', x.calls)
             order by x.leads desc, pe.name nulls last, x.owner_person_id nulls last)
      from (
        select po.owner_person_id, sum(po.leads)::bigint as leads,
               sum(po.my_leads)::bigint as my_leads,
               sum(po.dcd)::bigint as dcd,
               sum(po.calls_today)::bigint as calls_today,
               sum(po.promises_due)::bigint as promises_due,
               sum(po.going_quiet)::bigint as going_quiet,
               sum(po.ready_to_enrol)::bigint as ready_to_enrol,
               sum(po.enrolled)::bigint as enrolled,
               sum(po.enrolled_month)::bigint as enrolled_month,
               coalesce(sum(po.calls), 0)::bigint as calls
        from pod_owner po
        group by po.owner_person_id
        order by sum(po.leads) desc, po.owner_person_id nulls last
        limit 500
      ) as x
      left join private.person pe on pe.person_id = x.owner_person_id), '[]'::jsonb) end,
    'by_pod', case when v.app_role in ('leadership', 'admin') then coalesce((
      select jsonb_agg(jsonb_build_object(
               'pod', x.pod, 'owners', x.owners,
               'leads', x.leads, 'my_leads', x.my_leads, 'dcd', x.dcd, 'calls_today', x.calls_today,
               'promises_due', x.promises_due, 'going_quiet', x.going_quiet,
               'ready_to_enrol', x.ready_to_enrol, 'enrolled', x.enrolled,
               'enrolled_this_month', x.enrolled_month, 'calls', x.calls)
             order by x.leads desc, x.pod nulls last)
      from (
        select po.pod, count(po.owner_person_id) as owners, sum(po.leads)::bigint as leads,
               sum(po.my_leads)::bigint as my_leads,
               sum(po.dcd)::bigint as dcd,
               sum(po.calls_today)::bigint as calls_today,
               sum(po.promises_due)::bigint as promises_due,
               sum(po.going_quiet)::bigint as going_quiet,
               sum(po.ready_to_enrol)::bigint as ready_to_enrol,
               sum(po.enrolled)::bigint as enrolled,
               sum(po.enrolled_month)::bigint as enrolled_month,
               coalesce(sum(po.calls), 0)::bigint as calls
        from pod_owner po
        group by po.pod
        order by sum(po.leads) desc, po.pod nulls last
        limit 200
      ) as x), '[]'::jsonb) end)
  into v_out;

  return v_out;
end
$$;

reset role;
