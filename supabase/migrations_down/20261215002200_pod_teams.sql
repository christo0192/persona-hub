-- Down for 20261215002200_pod_teams: refuses while teams come from the pod mapping (switch back to
-- HR first), while any lead does not carry its HR manager (finish the apply first), and while an
-- admin apply ran in the last 30 minutes. Drops the trigger, the new functions and the
-- worker.pod_member view, private.pod_leader and private.pod_member (the stored mapping and every
-- pod decision), the five person columns and the flag rows team_source and team_apply; recreates
-- worker.person with the grants of 20261202000600; restores api.me and api.admin_list_people
-- (20261203000700), api.lead_filter_options and api.home_breakdown (20261208001500) and
-- worker.access_check (20261204000800) as they were. No lead row is changed.

set role hub_api;

do $$
declare
  v_out_of_step bigint;
begin
  if exists (select 1 from private.app_flag f where f.name = 'team_source' and f.value = '"pod"'::jsonb) then
    raise exception 'switch teams back to HR first'
      using errcode = '55000', detail = 'teams come from the pod mapping (private.app_flag team_source)';
  end if;
  -- after a flip back to HR every lead must carry its HR manager again before the tools to finish
  -- that are dropped: refuse while any lead differs from the HR rule, or an admin apply is running
  select count(*) into v_out_of_step
    from private.lead l
    left join private.team_rows('hr') t on t.person_id = l.owner_person_id
   where l.removed_at is null and l.manager_person_id is distinct from t.team_manager_id;
  if v_out_of_step > 0 then
    raise exception 'finish the teams apply first: % leads do not carry their HR manager', v_out_of_step
      using errcode = '55000',
            detail = 'Admin, Teams and pods: press Apply now (or wait for the next facts run) until none remain';
  end if;
  if exists (select 1 from private.app_flag f
              where f.name = 'team_apply' and f.updated_at > now() - interval '30 minutes') then
    raise exception 'finish the teams apply first: an admin apply ran in the last 30 minutes'
      using errcode = '55000', detail = 'wait until Admin, Teams and pods shows no apply under way';
  end if;
end
$$;

drop trigger if exists lead_team_guard_insert on private.lead;
drop trigger if exists lead_team_guard_update on private.lead;

drop function if exists api.admin_teams();
drop function if exists api.admin_decide_pod(text, text, bigint);
drop function if exists api.admin_set_team_source(text, integer, integer);
drop function if exists api.admin_apply_teams(integer);
drop function if exists worker.lock_teams();
drop function if exists worker.apply_person_teams();

-- api.me as in 20261203000700
create or replace function api.me()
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

-- api.lead_filter_options as in 20261208001500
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

-- api.home_breakdown as in 20261208001500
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

-- api.admin_list_people as in 20261203000700
create or replace function api.admin_list_people(p_q text default null, p_cursor text default null)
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

-- worker.access_check as in 20261204000800
create or replace function worker.access_check()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_claims   text;
  v_sub      text;
  v_domain   text;
  v_user     record;
  v_ctx      private.access_ctx;
  v_person   private.person%rowtype;
  v_has_hr   boolean;
  v_expected bigint;
  v_api      bigint;
  v_checked  integer;
  v_diffs    jsonb;
begin
  v_claims := current_setting('request.jwt.claims', true);
  v_sub := current_setting('request.jwt.claim.sub', true);
  v_checked := 0;
  v_diffs := '[]'::jsonb;

  select f.value #>> '{}' into v_domain
  from private.app_flag f
  where f.name = 'allowed_email_domain' and jsonb_typeof(f.value) = 'string';

  for v_user in
    select u.user_id, u.email, u.disabled_by_admin from private.app_user u order by u.user_id
  loop
    v_checked := v_checked + 1;

    -- expected, from the rules
    select * into v_person from private.person p where p.email = v_user.email;
    v_has_hr := found;
    if v_user.disabled_by_admin
       or v_domain is null or v_domain = ''
       or split_part(v_user.email, '@', 2) <> lower(v_domain)
       or (v_has_hr and not v_person.is_active) then
      v_expected := 0;
    elsif exists (select 1 from private.admin_email a where a.email = v_user.email)
       or exists (select 1 from private.leadership_allowlist a where a.email = v_user.email) then
      select count(*) into v_expected from private.lead l where l.removed_at is null;
    elsif v_has_hr then
      select count(*) into v_expected
      from private.lead l
      where l.removed_at is null
        and (l.owner_person_id = v_person.person_id
             or l.owner_person_id in (
               select r.person_id from private.person r where r.manager_email = v_person.email));
    else
      v_expected := 0;
    end if;

    -- api, through the API's own identity check and scope predicate
    v_api := 0;
    begin
      perform pg_catalog.set_config('request.jwt.claim.sub', '', true);
      perform pg_catalog.set_config('request.jwt.claims',
        jsonb_build_object('sub', v_user.user_id::text, 'role', 'authenticated')::text, true);
      v_ctx := private.current_access();
      select count(*) into v_api from private.lead l where private.in_scope(l, v_ctx);
    exception when sqlstate '42501' then
      v_api := 0;  -- refused: no role, disabled, inactive, outside the domain
    end;

    if v_expected <> v_api then
      v_diffs := v_diffs || jsonb_build_array(jsonb_build_object(
        'user_key', left(encode(pg_catalog.sha256(convert_to(v_user.user_id::text, 'UTF8')), 'hex'), 16),
        'expected', v_expected,
        'api', v_api));
    end if;
  end loop;

  -- put the request claims back as they were
  perform pg_catalog.set_config('request.jwt.claims', coalesce(v_claims, ''), true);
  perform pg_catalog.set_config('request.jwt.claim.sub', coalesce(v_sub, ''), true);

  return jsonb_build_object('users_checked', v_checked, 'differences', v_diffs);
end
$$;

drop function if exists private.lead_team_guard();
drop function if exists private.lead_team_guard_inserted();
drop function if exists private.team_preview(text);
drop function if exists private.pod_proposals(text[]);
drop function if exists private.pods_in_use();
drop function if exists private.apply_teams(integer, text);
drop function if exists private.note_team_apply(bigint, text);
drop function if exists private.apply_lead_teams(integer);
drop function if exists private.teams_remaining();
drop function if exists private.teams_changing(text);
drop function if exists private.apply_person_teams();
drop function if exists private.team_rows(text);
drop function if exists private.leads_a_team(private.person);
drop function if exists private.team_source();
drop function if exists private.teams_lock_or_busy();
drop function if exists private.team_count(jsonb);
drop function if exists private.team_time(jsonb);

drop view if exists worker.pod_member;
drop view if exists worker.person;
drop table if exists private.pod_leader;
drop table if exists private.pod_member;

alter table private.person
  drop constraint if exists person_mapped,
  drop column if exists team_from,
  drop column if exists team_manager_id,
  drop column if exists team_pod,
  drop column if exists map_state,
  drop column if exists mapped_pod;

drop function if exists private.pod_key(text);

create view worker.person as select * from private.person;
revoke all on worker.person from public, anon, authenticated, service_role;
grant select on worker.person to hub_worker;
grant insert (email, name, pa_name, manager_email, manager_name_raw, level, role_hr, pod, is_active,
              hr_synced_at)
  on worker.person to hub_worker;
grant update (name, pa_name, manager_email, manager_name_raw, level, role_hr, pod, is_active, hr_synced_at)
  on worker.person to hub_worker;

delete from private.app_flag where name in ('team_source', 'team_apply');

reset role;
