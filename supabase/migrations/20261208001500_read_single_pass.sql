-- Three slow reads, the same results in fewer passes (docs/loadtest.md, "Why the slow calls are
-- slow" and "Options"). How each is computed changes; what it returns does not.
-- db/tests/test_read_single_pass.py calls the old and the new text side by side.
--
--   api.lead_filter_options  Before: the per-lead state went into a CTE (one row per lead in
--                            scope, written to disk when larger than work_mem) and about a dozen
--                            sub-queries read it again: one per bucket, per stage group, the to-do
--                            counts, enrolled, prior customer, personas, pods and advisors.
--                            Now: one grouped pass over the leads in scope with three grouping
--                            sets, (bucket, status), (persona, state, to-do reason, enrolled,
--                            prior customer) and (pod, owner), into a small CTE of group counts;
--                            every number in the result is a sum over those groups.
--   api.home_breakdown       Before: the same CTE, then separate passes over it by persona, by
--                            status, by owner, by pod and a join to the lead items.
--                            Now: one grouped pass with three grouping sets, (persona), (bucket,
--                            status) and (pod, owner) with every per-owner count; the owner rows
--                            and the pod rows are sums over the (pod, owner) groups (owners per
--                            pod = the (pod, owner) groups with an owner). The top objection
--                            themes join the lead items to the leads in scope directly: a
--                            different grouping key (items by theme), so its own pass; for an
--                            advisor or a manager it also repeats the owner/manager test that
--                            in_scope applies to them (as api.recent_calls does), so their leads
--                            can come from the owner and manager indexes.
--   api.admin_ops_status     Before: the 7-day quality chart ran four sub-queries per day, each
--                            reading the whole analysis_job or call_analysis table and turning
--                            every row's timestamp into an IST date.
--                            Now: one grouped pass over analysis_job (with its transcript_seen row)
--                            and one over call_analysis, each limited to the 7 IST days by a
--                            range on the timestamp itself (from 00:00 IST on the first day to
--                            00:00 IST after today), then joined to the 7 days. The call counts
--                            are still one pass over private.call: nothing else in the function
--                            reads that table, so there is no scan to share.
--
-- Why the results cannot change:
--   * every lead in scope falls in exactly one group of each grouping set (a null key is a group
--     of its own), so a count over the leads equals the sum of the counts of the groups that
--     meet the same condition; the conditions are the same expressions as before;
--   * the owners of a pod are the distinct non-null owners among its leads, which are the
--     (pod, owner) groups with a non-null owner;
--   * the old top-objection join read the in-scope CTE, which holds one row per lead in scope
--     (lead_persona and the open-promise aggregate have at most one row per lead, lead_state
--     exactly one), so joining the items to the in-scope leads matches the same item rows;
--   * an IST date of a timestamp equals day d exactly when the timestamp is from 00:00 IST on d
--     (inclusive) to 00:00 IST on d + 1 (exclusive): Asia/Kolkata keeps one offset all year;
--   * the left join to transcript_seen meets at most one row (its key is the job's key), so the
--     job count is unchanged, and a job without that row gives a null duration, which the
--     percentiles leave out as the old inner join did; a day with no row is 0 / null as before;
--   * sums of counts are cast back to bigint, so every number keeps its type and its text.
--
-- No table, index, grant or setting changes. Same arguments, result keys, scope, rate checks,
-- logging (only admin_ops_status logs, as before), owner hub_api, security definer and
-- search_path ''. create or replace keeps each function's grants.

set role hub_api;

-- ---------------------------------------------------------------------------
-- api.lead_filter_options: as in 20261204000900, counted in one grouped pass.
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
-- api.home_breakdown: as in 20261204000900, counted in one grouped pass.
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
    select g.pod, g.owner_person_id, g.leads, g.my_leads, g.calls_today, g.promises_due, g.going_quiet,
           g.ready_to_enrol, g.enrolled, g.enrolled_month, g.calls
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
               'person_id', x.owner_person_id, 'name', pe.name, 'pod', pe.pod,
               'leads', x.leads, 'my_leads', x.my_leads, 'calls_today', x.calls_today,
               'promises_due', x.promises_due, 'going_quiet', x.going_quiet,
               'ready_to_enrol', x.ready_to_enrol, 'enrolled', x.enrolled,
               'enrolled_this_month', x.enrolled_month, 'calls', x.calls)
             order by x.leads desc, pe.name nulls last, x.owner_person_id nulls last)
      from (
        select po.owner_person_id, sum(po.leads)::bigint as leads,
               sum(po.my_leads)::bigint as my_leads,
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
               'leads', x.leads, 'my_leads', x.my_leads, 'calls_today', x.calls_today,
               'promises_due', x.promises_due, 'going_quiet', x.going_quiet,
               'ready_to_enrol', x.ready_to_enrol, 'enrolled', x.enrolled,
               'enrolled_this_month', x.enrolled_month, 'calls', x.calls)
             order by x.leads desc, x.pod nulls last)
      from (
        select po.pod, count(po.owner_person_id) as owners, sum(po.leads)::bigint as leads,
               sum(po.my_leads)::bigint as my_leads,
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

-- ---------------------------------------------------------------------------
-- api.admin_ops_status: as in 20261203000700, with the 7-day chart in one grouped pass per table.
-- ---------------------------------------------------------------------------
create or replace function api.admin_ops_status()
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
    -- The last 7 IST days: one grouped pass over the done jobs and one over the call analyses,
    -- each limited by a range on the timestamp itself (00:00 IST on the first day to 00:00 IST
    -- after today), then joined to the days. A job has at most one transcript_seen row (same key).
    'daily', (
      select jsonb_agg(jsonb_build_object(
               'day', d.day,
               'analysed', coalesce(a.analysed, 0),
               'median_minutes', a.median_minutes,
               'p90_minutes', a.p90_minutes,
               'quote_pass_rate', q.quote_pass_rate)
             order by d.day desc)
      from (select g.d::date as day from generate_series((v_today - 6)::timestamp, v_today::timestamp, interval '1 day') as g (d)) as d
      left join (
        select (j.finished_at at time zone 'Asia/Kolkata')::date as day,
               count(*) as analysed,
               round((percentile_cont(0.5) within group (
                        order by extract(epoch from (j.finished_at - t.first_seen_at)) / 60))::numeric, 1)
                 as median_minutes,
               round((percentile_cont(0.9) within group (
                        order by extract(epoch from (j.finished_at - t.first_seen_at)) / 60))::numeric, 1)
                 as p90_minutes
        from private.analysis_job j
        left join private.transcript_seen t on t.call_id = j.call_id and t.transcript_id = j.transcript_id
        where j.state = 'done'
          and j.finished_at >= ((v_today - 6)::timestamp at time zone 'Asia/Kolkata')
          and j.finished_at < ((v_today + 1)::timestamp at time zone 'Asia/Kolkata')
        group by 1
      ) as a on a.day = d.day
      left join (
        select (ca.created_at at time zone 'Asia/Kolkata')::date as day,
               round(avg((ca.checks ->> 'quote_pass_rate')::numeric), 4) as quote_pass_rate
        from private.call_analysis ca
        where jsonb_typeof(ca.checks -> 'quote_pass_rate') = 'number'
          and ca.created_at >= ((v_today - 6)::timestamp at time zone 'Asia/Kolkata')
          and ca.created_at < ((v_today + 1)::timestamp at time zone 'Asia/Kolkata')
        group by 1
      ) as q on q.day = d.day))
  into v_out;

  perform private.log_access(v, 'admin', null, jsonb_build_object('fn', 'admin_ops_status'), 1);
  return v_out;
end
$$;

reset role;
