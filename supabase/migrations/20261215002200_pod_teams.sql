-- Teams from the pod mapping: a second source of teams beside HR reporting lines.
--
-- Today a manager's team is everyone whose HR manager resolves to them, and each lead carries
-- manager_person_id from that. This change adds the pod mapping (advisor name -> pod label,
-- written by the facts sync), an admin-edited table of pod leaders, a switch (private.app_flag
-- team_source: 'hr' as deployed, 'pod' after an admin flips it) and one SQL rule,
-- private.team_rows(source), that gives every person a team pod and a team manager for either
-- source. private.in_scope, private.current_access, private.resolve_role and private.access_ctx
-- keep their exact text: scope still reads only the lead row (owner or manager_person_id); what
-- changes, in pod mode only, is the value of manager_person_id.
--
-- Tables (RLS on, no policies, no grant to any API role, like every private table):
--   private.pod_member  the last good pod mapping, one row per normalised advisor spelling, with
--                       how it matched a person; written by the facts sync (worker.pod_member)
--   private.pod_leader  one row per decided pod: a leader, or no leader; written only by
--                       api.admin_decide_pod. Undecided is the absence of a row.
-- private.person gains mapped_pod and map_state (written by the facts sync) and team_pod,
-- team_manager_id and team_from (written only by SQL: private.apply_person_teams).
-- worker.person is recreated with the new columns (same grants, plus update on mapped_pod and
-- map_state); worker.pod_member is new.
--
-- The switch never depends on one long statement: api.admin_set_team_source checks the gates
-- and the previewed number of changing leads, sets the flag, gives every person their team and
-- moves at most one batch of leads (500 to 20000, default 5000) in its transaction;
-- api.admin_apply_teams moves the next batch, in lead_id order, until nothing remains. Each call
-- is idempotent and reads the leads once; a reload continues where it stopped (the flag row
-- team_apply records that an admin apply moved a batch; it counts as under way for 30 minutes).
-- The facts run brings every lead it reads in step as well. A pod decision in HR mode never moves
-- a lead. Admin team changes take the admins' own lock and then the teams lock, both without
-- waiting: admin_busy (another admin) or sync_running (a facts run's write transaction).
--
-- Triggers lead_team_guard_update and _insert: in pod mode only, a lead written with a new owner or
-- another manager, or inserted, gets its owner's team manager. In HR mode they change nothing, so
-- an older worker writing HR managers is untouched; a write that leaves owner and manager as they
-- were calls no trigger function at all.
--
-- Worker functions (security definer as hub_api, search_path '', execute for hub_worker only):
--   worker.lock_teams()           the facts run's first statement: waits for the teams lock
--   worker.apply_person_teams()   person.team_* for the current switch; {team_source, people_changed}
-- Admin API (admin only, rate action admin, logged as admin with fn):
--   api.admin_teams(), api.admin_decide_pod(text, text, bigint), api.admin_set_team_source(text,
--   integer, integer), api.admin_apply_teams(integer)
-- Changed API: api.me (team values in pod mode, keys team_source and leads_pods),
--   api.lead_filter_options and api.home_breakdown (a PA's pod is coalesce(team_pod, pod)),
--   api.admin_list_people (team and mapping fields). worker.access_check writes the pod rule out
--   again in pod mode.
--
-- The deploy changes no access: the switch is 'hr', every person's team is filled with today's
-- HR manager, and no lead row is rewritten (a notice reports leads out of step, expected 0).

set role hub_api;

-- ---------------------------------------------------------------------------
-- The switch
-- ---------------------------------------------------------------------------

insert into private.app_flag (name, value) values ('team_source', '"hr"'::jsonb)
on conflict (name) do nothing;

-- ---------------------------------------------------------------------------
-- Tables and columns
-- ---------------------------------------------------------------------------

-- Lower case, single spaces, trimmed; null for an empty label. The facts sync's Python rule
-- is " ".join(s.split()).lower().
create function private.pod_key(p_label text)
returns text
language sql
immutable
parallel safe
set search_path = ''
as $$ select nullif(lower(btrim(regexp_replace(p_label, '\s+', ' ', 'g'))), '') $$;

create table private.pod_member (
  pa_key      text primary key check (length(pa_key) between 1 and 200 and pa_key = lower(pa_key)),
  pa_name     text not null check (length(pa_name) between 1 and 200),
  pod         text check (length(pod) between 1 and 100),
  pod_state   text not null check (pod_state in ('ok', 'empty', 'conflict')),
  match_state text not null default 'none' check (match_state in ('pa_name', 'alias', 'ambiguous', 'none')),
  person_id   bigint references private.person (person_id),
  synced_at   timestamptz not null default now(),
  constraint pod_member_pod check ((pod_state = 'ok') = (pod is not null)),
  constraint pod_member_match check ((match_state in ('pa_name', 'alias')) = (person_id is not null))
);

create table private.pod_leader (
  pod_key          text primary key,
  pod              text not null check (length(pod) between 1 and 100),
  decision         text not null check (decision in ('leader', 'no_leader')),
  leader_person_id bigint references private.person (person_id),
  decided_by       text not null check (length(decided_by) between 1 and 254),
  decided_at       timestamptz not null default now(),
  constraint pod_leader_key check (pod_key = lower(btrim(regexp_replace(pod, '\s+', ' ', 'g')))),
  constraint pod_leader_leader check ((decision = 'leader') = (leader_person_id is not null))
);
create index pod_leader_leader_idx on private.pod_leader (leader_person_id);

-- Persons are never deleted (leavers are set inactive), so these foreign keys have no on delete
-- action: deleting a person a team or a pod still names is refused, which is the safe side.
alter table private.person
  add column mapped_pod      text check (length(mapped_pod) between 1 and 100),
  add column map_state       text not null default 'not_loaded' check (map_state in
                               ('not_loaded', 'pa_name', 'alias', 'no_row', 'empty_pod', 'conflict', 'ambiguous')),
  add column team_pod        text check (length(team_pod) between 1 and 100),
  add column team_manager_id bigint references private.person (person_id),
  add column team_from       text check (team_from in ('hr', 'mapping', 'hr_fallback', 'none')),
  add constraint person_mapped check ((mapped_pod is not null) = (map_state in ('pa_name', 'alias')));

alter table private.pod_member enable row level security;
alter table private.pod_leader enable row level security;
revoke all on private.pod_member, private.pod_leader from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- Worker views and grants
-- ---------------------------------------------------------------------------
-- worker.person is a select * view (frozen at creation), so it is recreated with the new
-- columns and the grants of 20261202000600, plus update on mapped_pod and map_state. team_pod,
-- team_manager_id and team_from get no worker grant: only SQL writes them. The worker has no
-- view on pod_leader or on the team_source flag.

drop view worker.person;
create view worker.person as select * from private.person;
create view worker.pod_member as select * from private.pod_member;
revoke all on worker.person, worker.pod_member from public, anon, authenticated, service_role;
grant select on worker.person, worker.pod_member to hub_worker;
grant insert (email, name, pa_name, manager_email, manager_name_raw, level, role_hr, pod, is_active,
              hr_synced_at)
  on worker.person to hub_worker;
grant update (name, pa_name, manager_email, manager_name_raw, level, role_hr, pod, is_active, hr_synced_at,
              mapped_pod, map_state)
  on worker.person to hub_worker;
grant insert (pa_key, pa_name, pod, pod_state, match_state, person_id, synced_at)
  on worker.pod_member to hub_worker;
grant update (pa_name, pod, pod_state, match_state, person_id, synced_at) on worker.pod_member to hub_worker;
grant delete on worker.pod_member to hub_worker;

-- ---------------------------------------------------------------------------
-- The team rule
-- ---------------------------------------------------------------------------

-- 'pod' only when the flag is exactly "pod"; a missing or damaged flag is 'hr' (today).
create function private.team_source()
returns text
language sql
stable
set search_path = ''
as $$
  select case when exists (select 1 from private.app_flag f
                            where f.name = 'team_source' and f.value = '"pod"'::jsonb)
              then 'pod' else 'hr' end
$$;

-- May this person lead a pod now: a manager in HR (level L4 or L5, or the HR role Manager), or on
-- the admin list or the leadership allowlist. Written from the HR facts, like the role rule, and
-- not through private.resolve_role, so a sign-in setting can never take every pod's leader away.
create function private.leads_a_team(p private.person)
returns boolean
language sql
stable
set search_path = ''
as $$
  select upper(p.level) in ('L4', 'L5') or lower(p.role_hr) = 'manager'
         or exists (select 1 from private.admin_email a where a.email = p.email)
         or exists (select 1 from private.leadership_allowlist a where a.email = p.email)
$$;

-- Every person's team for a source.
--   HR mode (p_source not 'pod'): no team pod; the manager is the person whose email is the
--     person's manager_email (never themselves), exactly as the facts sync computes it today.
--   Pod mode: the team pod is the mapped pod, else the HR pod (an empty HR pod counts as none);
--     the manager is the pod's confirmed leader when the decision is 'leader', the leader is
--     active, still a manager in HR or on the admin or leadership list (private.leads_a_team), and
--     is not the person; else nobody (a leader who leaves or is moved down in HR fails closed).
create function private.team_rows(p_source text)
returns table (person_id bigint, team_pod text, team_manager_id bigint, team_from text)
language sql
stable
set search_path = ''
as $$
  select p.person_id,
         case when p_source = 'pod' then x.label end,
         case when p_source = 'pod' then (
                select ld.person_id
                  from private.pod_leader pl
                  join private.person ld on ld.person_id = pl.leader_person_id
                 where pl.pod_key = private.pod_key(x.label)
                   and pl.decision = 'leader' and ld.is_active and ld.person_id <> p.person_id
                   and private.leads_a_team(ld))
              else (select m.person_id from private.person m
                     where m.email = p.manager_email and m.person_id <> p.person_id)
         end,
         case when p_source is distinct from 'pod' then 'hr'
              when p.mapped_pod is not null then 'mapping'
              when x.label is not null then 'hr_fallback'
              else 'none' end
    from private.person p
    cross join lateral (
      select coalesce(p.mapped_pod, case when private.pod_key(p.pod) is not null then p.pod end) as label) as x
$$;

-- Stores team_rows(team_source()) on private.person (changed rows only); returns how many changed.
create function private.apply_person_teams()
returns bigint
language plpgsql
volatile
set search_path = ''
as $$
declare
  v_n bigint;
begin
  update private.person p
     set team_pod = t.team_pod, team_manager_id = t.team_manager_id, team_from = t.team_from
    from private.team_rows(private.team_source()) t
   where p.person_id = t.person_id
     and (p.team_pod, p.team_manager_id, p.team_from)
         is distinct from (t.team_pod, t.team_manager_id, t.team_from);
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

-- Leads that are not removed whose manager differs from their owner's stored team manager (an
-- unowned lead: from null). Read after private.apply_person_teams().
create function private.teams_remaining()
returns bigint
language sql
stable
set search_path = ''
as $$
  select count(*)
    from private.lead l
    left join private.person o on o.person_id = l.owner_person_id
   where l.removed_at is null
     and l.manager_person_id is distinct from o.team_manager_id
$$;

-- How many leads that are not removed would change manager under team_rows(p_to): the
-- preview's leads_changing, counted without the per-manager figures.
create function private.teams_changing(p_to text)
returns bigint
language sql
stable
set search_path = ''
as $$
  select count(*)
    from private.lead l
    left join private.team_rows(p_to) t on t.person_id = l.owner_person_id
   where l.removed_at is null
     and l.manager_person_id is distinct from t.team_manager_id
$$;

-- Moves at most p_batch out-of-step leads (all when null), in lead_id order, to their owner's
-- stored team manager. Removed leads are never touched. One pass over the leads: the out-of-step
-- set is read once, counted and cut to the batch. Returns {applied, remaining, total}.
create function private.apply_lead_teams(p_batch integer)
returns jsonb
language plpgsql
volatile
set search_path = ''
as $$
declare
  v_applied bigint;
  v_total   bigint;
begin
  with oos as materialized (
    select l.lead_id, o.team_manager_id
      from private.lead l
      left join private.person o on o.person_id = l.owner_person_id
     where l.removed_at is null
       and l.manager_person_id is distinct from o.team_manager_id
  ),
  todo as (
    select oos.lead_id, oos.team_manager_id from oos order by oos.lead_id limit p_batch
  ),
  moved as (
    update private.lead l
       set manager_person_id = t.team_manager_id
      from todo t
     where l.lead_id = t.lead_id
    returning 1
  )
  select (select count(*) from moved), (select count(*) from oos) into v_applied, v_total;
  return jsonb_build_object('applied', v_applied, 'remaining', v_total - v_applied, 'total', v_total);
end
$$;

-- The flag row team_apply says an admin apply is under way (so the Admin page continues it after
-- a reload); it goes when nothing remains.
create function private.note_team_apply(p_remaining bigint, p_by text)
returns void
language plpgsql
volatile
set search_path = ''
as $$
begin
  if p_remaining > 0 then
    insert into private.app_flag as f (name, value, updated_at)
    values ('team_apply', jsonb_build_object('since', now(), 'by', p_by), now())
    on conflict (name) do update set updated_at = now();
  else
    delete from private.app_flag f where f.name = 'team_apply';
  end if;
end
$$;

-- People's teams for the current switch, then one batch of leads. Returns {team_source,
-- people_changed, applied, remaining}.
create function private.apply_teams(p_batch integer, p_by text)
returns jsonb
language plpgsql
volatile
set search_path = ''
as $$
declare
  v_people bigint;
  v_leads  jsonb;
begin
  v_people := private.apply_person_teams();
  v_leads := private.apply_lead_teams(p_batch);
  perform private.note_team_apply((v_leads ->> 'remaining')::bigint, p_by);
  return jsonb_build_object('team_source', private.team_source(), 'people_changed', v_people,
                            'applied', v_leads -> 'applied', 'remaining', v_leads -> 'remaining');
end
$$;

-- Admin side of the locks: never waits. First the admins' own lock (another admin's team change
-- holds it: admin_busy), then the teams lock (only a facts run's write transaction holds it
-- otherwise: sync_running).
create function private.teams_lock_or_busy()
returns void
language plpgsql
volatile
set search_path = ''
as $$
begin
  if not pg_catalog.pg_try_advisory_xact_lock(7310245188023) then
    raise exception 'invalid_state' using errcode = '55000', detail = 'admin_busy';
  end if;
  if not pg_catalog.pg_try_advisory_xact_lock(7310245188022) then
    raise exception 'invalid_state' using errcode = '55000', detail = 'sync_running';
  end if;
end
$$;

-- In pod mode a lead written by anyone gets its owner's team manager. The facts run writes leads
-- one upsert at a time, so the guard must cost nothing when nothing changes:
--   lead_team_guard_update  BEFORE UPDATE, per row, only when the owner or the manager changes
--                           (the WHEN clause is checked without calling any function): one query
--                           (the flag row and the owner's person row, both by primary key) sets
--                           the manager; HR mode leaves the row as written.
--   lead_team_guard_insert  AFTER INSERT, per row actually inserted (an upsert that updates an
--                           existing lead does not fire it): in pod mode one update corrects the
--                           new row when its manager differs.
-- A lead whose owner and manager a statement leaves as they were keeps what it had: the apply and
-- the facts run's repair are what bring a stale lead in step.
create function private.lead_team_guard()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_manager bigint;
begin
  select o.team_manager_id into v_manager
    from private.app_flag f
    left join private.person o on o.person_id = new.owner_person_id
   where f.name = 'team_source' and f.value = '"pod"'::jsonb;
  if found then
    new.manager_person_id := v_manager;
  end if;
  return new;
end
$$;

create function private.lead_team_guard_inserted()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  update private.lead l
     set manager_person_id = o.team_manager_id
    from private.app_flag f
    left join private.person o on o.person_id = new.owner_person_id
   where f.name = 'team_source' and f.value = '"pod"'::jsonb
     and l.lead_id = new.lead_id
     and l.manager_person_id is distinct from o.team_manager_id;
  return null;
end
$$;

create trigger lead_team_guard_update
  before update of owner_person_id, manager_person_id on private.lead
  for each row
  when (old.owner_person_id is distinct from new.owner_person_id
        or old.manager_person_id is distinct from new.manager_person_id)
  execute function private.lead_team_guard();
create trigger lead_team_guard_insert
  after insert on private.lead
  for each row execute function private.lead_team_guard_inserted();

-- ---------------------------------------------------------------------------
-- Pods in use, proposals and the preview
-- ---------------------------------------------------------------------------

-- Pods that are the would-be team pod (mapped pod, else HR pod) of an active person or of the
-- owner of a lead that is not removed; computed for pod mode whatever the switch.
create function private.pods_in_use()
returns table (pod_key text, pod text, active_members bigint, owned_leads bigint)
language sql
stable
set search_path = ''
as $$
  with w as (
    select p.person_id, p.is_active,
           coalesce(p.mapped_pod, case when private.pod_key(p.pod) is not null then p.pod end) as label
      from private.person p
  ),
  owned as (
    select l.owner_person_id, count(*) as n
      from private.lead l
     where l.removed_at is null and l.owner_person_id is not null
     group by l.owner_person_id
  )
  select private.pod_key(w.label),
         min(btrim(regexp_replace(w.label, '\s+', ' ', 'g'))),
         count(*) filter (where w.is_active),
         coalesce(sum(o.n), 0)::bigint
    from w
    left join owned o on o.owner_person_id = w.person_id
   where private.pod_key(w.label) is not null
   group by private.pod_key(w.label)
  having count(*) filter (where w.is_active) > 0 or coalesce(sum(o.n), 0) > 0
$$;

-- A proposal for every pod in use and every decided pod, never adopted by itself:
--   the pod is listed in no_leader_pods (sync_state facts / pod_mapping): no_leader;
--   else the active people in the managers' pod (anyone active when managers_pod is not set)
--   whose HR name or PA name holds the pod key as a whole word: exactly one is the proposed
--   leader; none or several: no proposal.
-- A missing or malformed managers_pod or no_leader_pods means "not set".
create function private.pod_proposals(p_keys text[] default null)
returns table (pod_key text, proposal text, person_id bigint, note text)
language sql
stable
set search_path = ''
as $$
  with d as (
    select coalesce((select s.detail from private.sync_state s
                      where s.lane = 'facts' and s.source = 'pod_mapping'), '{}'::jsonb) as detail
  ),
  cfg as (
    select case when jsonb_typeof(d.detail -> 'managers_pod') = 'string'
                then private.pod_key(d.detail ->> 'managers_pod') end as managers_key,
           case when jsonb_typeof(d.detail -> 'no_leader_pods') = 'array'
                then array(select private.pod_key(e #>> '{}')
                             from jsonb_array_elements(d.detail -> 'no_leader_pods') as e
                            where jsonb_typeof(e) = 'string' and private.pod_key(e #>> '{}') is not null)
                else '{}'::text[] end as no_leader_keys
      from d
  ),
  pods as (
    select k.pod_key from unnest(p_keys) as k (pod_key) where p_keys is not null
    union
    select u.pod_key from private.pods_in_use() as u where p_keys is null
    union
    select pl.pod_key from private.pod_leader as pl where p_keys is null
  ),
  people as (
    select p.person_id,
           ' ' || coalesce(private.pod_key(p.name), '') || ' ' as name_k,
           ' ' || coalesce(private.pod_key(p.pa_name), '') || ' ' as pa_k
      from private.person p
     cross join cfg
     where p.is_active
       and (cfg.managers_key is null or private.pod_key(p.mapped_pod) = cfg.managers_key)
  ),
  cand as (
    select pods.pod_key, count(pe.person_id) as n, min(pe.person_id) as first_id
      from pods
      left join people pe
        on position(' ' || pods.pod_key || ' ' in pe.name_k) > 0
        or position(' ' || pods.pod_key || ' ' in pe.pa_k) > 0
     group by pods.pod_key
  )
  select c.pod_key,
         case when c.pod_key = any (cfg.no_leader_keys) then 'no_leader'
              when c.n = 1 then 'leader'
              else 'none' end,
         case when not (c.pod_key = any (cfg.no_leader_keys)) and c.n = 1 then c.first_id end,
         case when c.pod_key = any (cfg.no_leader_keys) then 'configured_no_leader'
              when c.n = 1 then 'name_in_managers_pod'
              when c.n = 0 then 'no_candidate'
              else 'several_candidates' end
    from cand c
   cross join cfg
$$;

-- For every lead that is not removed: its stored manager ("now") against team_rows(p_to) of its
-- owner ("after"; no owner: null). managers: everyone with leads in or out, most changed first,
-- at most 100; leads_now and leads_after count leads they manage (never their own).
-- leads_pod_changing: pod mode only, leads whose pod differs from the owner's team pod.
create function private.team_preview(p_to text)
returns jsonb
language sql
stable
set search_path = ''
as $$
  with t as (
    select * from private.team_rows(p_to)
  ),
  l as (
    select l.owner_person_id as owner_id, l.manager_person_id as now_id, t.team_manager_id as after_id,
           l.pod as lead_pod, t.team_pod
      from private.lead l
      left join t on t.person_id = l.owner_person_id
     where l.removed_at is null
  ),
  m as (
    select x.person_id,
           count(*) filter (where x.side = 'now') as leads_now,
           count(*) filter (where x.side = 'after') as leads_after,
           count(*) filter (where x.side = 'after' and x.changed) as leads_in,
           count(*) filter (where x.side = 'now' and x.changed) as leads_out
      from (
        select l.now_id as person_id, 'now' as side, l.now_id is distinct from l.after_id as changed,
               l.owner_id
          from l where l.now_id is not null
        union all
        select l.after_id, 'after', l.now_id is distinct from l.after_id, l.owner_id
          from l where l.after_id is not null
      ) as x
     where x.person_id is distinct from x.owner_id
     group by x.person_id
  )
  select jsonb_build_object(
    'to', case when p_to = 'pod' then 'pod' else 'hr' end,
    'leads_checked', (select count(*) from l),
    'leads_changing', (select count(*) from l where l.now_id is distinct from l.after_id),
    'leads_gain_manager', (select count(*) from l where l.now_id is null and l.after_id is not null),
    'leads_lose_manager', (select count(*) from l where l.now_id is not null and l.after_id is null),
    'leads_move', (select count(*) from l where l.now_id <> l.after_id),
    'leads_pod_changing', case when p_to = 'pod' then (
        select count(*) from l
         where l.team_pod is not null and private.pod_key(l.lead_pod) is distinct from private.pod_key(l.team_pod)) end,
    'people_changing', (
        select count(*) from private.person p join t on t.person_id = p.person_id
         where p.is_active and p.team_manager_id is distinct from t.team_manager_id),
    'managers', coalesce((
        select jsonb_agg(jsonb_build_object(
                 'person_id', z.person_id, 'name', z.name, 'is_active', z.is_active, 'signed_in', z.signed_in,
                 'leads_now', z.leads_now, 'leads_after', z.leads_after,
                 'leads_in', z.leads_in, 'leads_out', z.leads_out)
               order by z.leads_in + z.leads_out desc, z.person_id)
          from (
            select m.*, p.name, p.is_active,
                   exists (select 1 from private.app_user u where u.person_id = p.person_id or u.email = p.email)
                     as signed_in
              from m
              join private.person p on p.person_id = m.person_id
             where m.leads_in + m.leads_out > 0
             order by m.leads_in + m.leads_out desc, m.person_id
             limit 100
          ) as z), '[]'::jsonb))
$$;

-- A whole number from a JSON value written by the facts sync, or null.
create function private.team_count(p_value jsonb)
returns bigint
language sql
immutable
set search_path = ''
as $$
  select case when jsonb_typeof(p_value) = 'number' then
           case when (p_value #>> '{}')::numeric between 0 and 1000000000000
                 and (p_value #>> '{}')::numeric = trunc((p_value #>> '{}')::numeric)
                then (p_value #>> '{}')::numeric::bigint end
         end
$$;

-- A time from a JSON value written by the facts sync, or null.
create function private.team_time(p_value jsonb)
returns timestamptz
language plpgsql
stable
set search_path = ''
as $$
begin
  if jsonb_typeof(p_value) is distinct from 'string' or length(p_value #>> '{}') > 40 then
    return null;
  end if;
  return (p_value #>> '{}')::timestamptz;
exception when others then
  return null;
end
$$;

-- ---------------------------------------------------------------------------
-- Worker functions
-- ---------------------------------------------------------------------------

-- The facts run's first statement in its write transaction: waits for the teams lock, held until
-- commit, so an admin team change never runs beside a facts run (admins only try the lock).
create function worker.lock_teams()
returns void
language sql
volatile
security definer
set search_path = ''
as $$ select pg_catalog.pg_advisory_xact_lock(7310245188022) $$;

-- person.team_* for the current switch (the lock is re-entrant and held until commit).
create function worker.apply_person_teams()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n bigint;
begin
  perform pg_catalog.pg_advisory_xact_lock(7310245188022);
  v_n := private.apply_person_teams();
  return jsonb_build_object('team_source', private.team_source(), 'people_changed', v_n);
end
$$;

-- ---------------------------------------------------------------------------
-- api.admin_teams: the switch, the mapping's health, people placed, every pod with its decision
-- and proposal, the people and names the mapping does not place, warnings, and the preview
-- towards the other source (admin only)
-- ---------------------------------------------------------------------------
create function api.admin_teams()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v           private.access_ctx;
  v_source    text;
  v_other     text;
  v_detail    jsonb;
  v_has_row   boolean;
  v_status    text;
  v_mapping   jsonb;
  v_people    jsonb;
  v_pods      jsonb;
  v_unmapped  jsonb;
  v_spellings jsonb;
  v_preview   jsonb;
  v_out_step  bigint;
  v_apply     jsonb;
  v_warnings  jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);

  v_source := private.team_source();
  v_other := case when v_source = 'pod' then 'hr' else 'pod' end;

  select s.detail into v_detail from private.sync_state s where s.lane = 'facts' and s.source = 'pod_mapping';
  v_has_row := found and jsonb_typeof(v_detail) = 'object';
  v_status := case
    when not v_has_row then 'off'
    when jsonb_typeof(v_detail -> 'status') = 'string' and v_detail ->> 'status' in ('ok', 'held', 'error', 'off')
      then v_detail ->> 'status'
    else 'error' end;
  v_mapping := jsonb_build_object(
    'configured', v_status <> 'off',
    'status', v_status,
    'reason', case when v_has_row and jsonb_typeof(v_detail -> 'reason') = 'string'
                    and (v_detail ->> 'reason') ~ '^[A-Za-z0-9_.]{1,80}$' then v_detail ->> 'reason' end,
    'read_at', case when v_has_row then private.team_time(v_detail -> 'read_at') end,
    'last_good_at', case when v_has_row then private.team_time(v_detail -> 'last_good_at') end,
    'spellings', case when v_has_row then private.team_count(v_detail -> 'spellings') end,
    'with_pod', case when v_has_row then private.team_count(v_detail -> 'with_pod') end,
    'empty', case when v_has_row then private.team_count(v_detail -> 'empty') end,
    'conflicts', case when v_has_row then private.team_count(v_detail -> 'conflicts') end,
    'labels', case when v_has_row then private.team_count(v_detail -> 'labels') end);

  select jsonb_build_object(
           'active', count(*),
           'placed_by_pa_name', count(*) filter (where p.map_state = 'pa_name'),
           'placed_by_alias', count(*) filter (where p.map_state = 'alias'),
           'no_row', count(*) filter (where p.map_state = 'no_row'),
           'empty_pod', count(*) filter (where p.map_state = 'empty_pod'),
           'conflict', count(*) filter (where p.map_state = 'conflict'),
           'ambiguous', count(*) filter (where p.map_state = 'ambiguous'),
           'not_loaded', count(*) filter (where p.map_state = 'not_loaded'),
           'pod_differs_from_hr', count(*) filter (
             where p.mapped_pod is not null and private.pod_key(p.mapped_pod) is distinct from private.pod_key(p.pod)))
    into v_people
    from private.person p
   where p.is_active;

  with u as materialized (
    select * from private.pods_in_use()
  ),
  keys as materialized (
    select u.pod_key from u
    union
    select pl.pod_key from private.pod_leader pl
  ),
  pr as (
    select * from private.pod_proposals((select coalesce(array_agg(k.pod_key), '{}') from keys k))
  ),
  pod_rows as (
    select k.pod_key, u.pod as pod_in_use, u.active_members, u.owned_leads,
           pl.pod as pod_decided, pl.decision, pl.decided_by, pl.decided_at,
           ld.person_id as leader_id, ld.name as leader_name, ld.is_active as leader_active,
           case when ld.person_id is not null
                then coalesce((private.resolve_role(ld.email)).app_role, 'none') end as leader_role,
           case when ld.person_id is not null then private.leads_a_team(ld) end as leader_manages,
           pr.proposal, pr.person_id as proposal_id, pr.note, cp.name as proposal_name
      from keys k
      left join u on u.pod_key = k.pod_key
      left join private.pod_leader pl on pl.pod_key = k.pod_key
      left join private.person ld on ld.person_id = pl.leader_person_id
      left join pr on pr.pod_key = k.pod_key
      left join private.person cp on cp.person_id = pr.person_id
  )
  select coalesce(jsonb_agg(jsonb_build_object(
           'pod', coalesce(r.pod_in_use, r.pod_decided),
           'pod_key', r.pod_key,
           'in_use', r.pod_in_use is not null,
           'active_members', coalesce(r.active_members, 0),
           'owned_leads', coalesce(r.owned_leads, 0),
           'decision', coalesce(r.decision, 'undecided'),
           'leader', case when r.leader_id is not null then jsonb_build_object(
                       'person_id', r.leader_id, 'name', r.leader_name, 'is_active', r.leader_active,
                       'role', r.leader_role) end,
           'decided_by', r.decided_by,
           'decided_at', r.decided_at,
           'proposal', jsonb_build_object(
                         'kind', coalesce(r.proposal, 'none'), 'person_id', r.proposal_id, 'name', r.proposal_name,
                         'note', coalesce(r.note, 'no_candidate')),
           'warnings', to_jsonb(array_remove(array[
                         case when r.pod_in_use is not null and r.decision is null then 'undecided' end,
                         case when r.leader_id is not null and not r.leader_active then 'leader_inactive' end,
                         case when r.leader_id is not null and r.leader_active and not r.leader_manages
                              then 'leader_not_manager' end], null)))
         order by r.pod_key), '[]'::jsonb)
    into v_pods
    from pod_rows r;

  select coalesce(jsonb_agg(jsonb_build_object(
           'person_id', x.person_id, 'name', x.name, 'map_state', x.map_state, 'hr_pod', x.pod)
         order by x.name, x.person_id), '[]'::jsonb)
    into v_unmapped
    from (
      select p.person_id, p.name, p.map_state, p.pod
        from private.person p
       where p.is_active and v_status <> 'off'
         and p.map_state in ('not_loaded', 'no_row', 'empty_pod', 'conflict', 'ambiguous')
       order by p.name, p.person_id
       limit 200
    ) as x;

  select coalesce(jsonb_agg(jsonb_build_object('pa_name', x.pa_name, 'pod', x.pod, 'match_state', x.match_state)
         order by x.pa_key), '[]'::jsonb)
    into v_spellings
    from (
      select m.pa_key, m.pa_name, m.pod, m.match_state
        from private.pod_member m
       where m.pod_state = 'ok' and m.match_state in ('none', 'ambiguous')
       order by m.pa_key
       limit 200
    ) as x;

  v_preview := private.team_preview(v_other);
  v_out_step := private.teams_changing(v_source);

  -- an apply is under way only while an admin call moved a batch in the last 30 minutes; an older
  -- marker (a closed tab, or leads the facts run finished) no longer hides the out-of-step alarm
  select jsonb_build_object(
           'pending', count(*) filter (where f.updated_at > now() - interval '30 minutes') > 0 and v_out_step > 0,
           'since', min(private.team_time(f.value -> 'since')),
           'remaining', v_out_step)
    into v_apply
    from private.app_flag f
   where f.name = 'team_apply';

  select jsonb_build_object(
           'pods_undecided', count(*) filter (where e -> 'warnings' ? 'undecided'),
           'leaders_inactive', count(*) filter (where e -> 'warnings' ? 'leader_inactive'),
           'leaders_not_manager', count(*) filter (where e -> 'warnings' ? 'leader_not_manager'),
           'people_unplaced', (v_people ->> 'no_row')::bigint + (v_people ->> 'empty_pod')::bigint
                              + (v_people ->> 'conflict')::bigint + (v_people ->> 'ambiguous')::bigint,
           'spellings_ambiguous', (select count(*) from private.pod_member m where m.match_state = 'ambiguous'),
           'out_of_step', v_out_step,
           'mapping_held', v_status in ('held', 'error'))
    into v_warnings
    from jsonb_array_elements(v_pods) as e;

  perform private.log_access(v, 'admin', null, jsonb_build_object('fn', 'admin_teams'), jsonb_array_length(v_pods));
  return jsonb_build_object(
    'team_source', v_source,
    'mapping', v_mapping,
    'people', v_people,
    'pods', v_pods,
    'unmapped_people', v_unmapped,
    'unmatched_spellings', v_spellings,
    'warnings', v_warnings,
    'apply', v_apply,
    'preview', v_preview);
end
$$;

-- ---------------------------------------------------------------------------
-- api.admin_decide_pod: who leads a pod (a person, nobody, or not decided yet). Admin only.
-- ---------------------------------------------------------------------------
-- p_decision: leader (p_person_id required: active in HR and a manager, leadership or admin),
-- no_leader, or undecided (the row goes). In pod mode the pod's leads move to the new manager:
-- people at once, the leads in batches (this call moves the first; api.admin_apply_teams the
-- rest). In HR mode nothing a user sees changes.
create function api.admin_decide_pod(p_pod text, p_decision text, p_person_id bigint default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_label  text;
  v_key    text;
  v_email  text;
  v_active boolean;
  v_role   text;
  v_people bigint;
  v_out    jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);
  perform private.require_writable();

  v_label := btrim(regexp_replace(p_pod, '\s+', ' ', 'g'));
  v_key := private.pod_key(p_pod);
  if v_key is null or length(v_label) > 100 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'pod';
  end if;
  if p_decision is null or p_decision not in ('leader', 'no_leader', 'undecided') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'decision';
  end if;
  if (p_decision = 'leader') <> (p_person_id is not null) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'person_id';
  end if;
  if p_decision = 'leader' then
    select p.email, p.is_active into v_email, v_active from private.person p where p.person_id = p_person_id;
    if not found then
      raise exception 'not_found' using errcode = 'P0002';
    end if;
    v_role := (private.resolve_role(v_email)).app_role;
    if not v_active or v_role is null or v_role not in ('manager', 'leadership', 'admin') then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'leader_not_manager';
    end if;
  end if;

  perform private.teams_lock_or_busy();

  if p_decision = 'undecided' then
    delete from private.pod_leader pl where pl.pod_key = v_key;
  else
    insert into private.pod_leader as pl (pod_key, pod, decision, leader_person_id, decided_by, decided_at)
    values (v_key, v_label, p_decision, p_person_id, v.email, now())
    on conflict (pod_key) do update
      set pod = excluded.pod, decision = excluded.decision, leader_person_id = excluded.leader_person_id,
          decided_by = excluded.decided_by, decided_at = excluded.decided_at;
  end if;

  if private.team_source() = 'pod' then
    v_out := private.apply_teams(5000, v.email);
  else
    -- HR mode: only the people's stored teams are refreshed; no lead is ever touched here.
    -- remaining is how many leads an explicit "Apply now" would move (0 in a healthy state).
    v_people := private.apply_person_teams();
    v_out := jsonb_build_object('team_source', 'hr', 'people_changed', v_people, 'applied', 0,
                                'remaining', private.teams_remaining());
  end if;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_decide_pod', 'pod', v_label, 'decision', p_decision, 'person_id', p_person_id,
                       'team_source', v_out -> 'team_source', 'applied', v_out -> 'applied',
                       'remaining', v_out -> 'remaining'), 1);
  return jsonb_build_object(
    'ok', true, 'pod', v_label, 'decision', p_decision, 'person_id', p_person_id,
    'team_source', v_out -> 'team_source', 'people_changed', v_out -> 'people_changed',
    'leads_changed', v_out -> 'applied', 'applied', v_out -> 'applied', 'remaining', v_out -> 'remaining');
end
$$;

-- ---------------------------------------------------------------------------
-- api.admin_set_team_source: flip the switch. Admin only.
-- ---------------------------------------------------------------------------
-- p_expect_leads is the preview's leads_changing the admin read; p_batch (500 to 20000, default
-- 5000) is how many leads this call moves. Refused with invalid_state and a detail:
--   mapping_not_loaded (to pod: no good mapping read yet), pods_undecided (to pod: a pod in use
--   has no decision), preview_stale (the preview no longer gives p_expect_leads), admin_busy
--   (another admin's team change is running), sync_running
--   (a facts run holds the teams lock), preview_mismatch (after the people's teams, the leads to
--   move differ from the preview; rolled back, never expected).
-- The same source again: {ok, changed: false, ...}, nothing written.
create function api.admin_set_team_source(p_source text, p_expect_leads integer, p_batch integer default 5000)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v         private.access_ctx;
  v_from    text;
  v_batch   integer;
  v_preview bigint;
  v_people  bigint;
  v_total   bigint;
  v_leads   jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);
  perform private.require_writable();

  if p_source is null or p_source not in ('hr', 'pod') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'source';
  end if;
  if p_expect_leads is null or p_expect_leads < 0 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'expect_leads';
  end if;
  v_batch := least(greatest(coalesce(p_batch, 5000), 500), 20000);

  perform private.teams_lock_or_busy();

  v_from := private.team_source();
  if v_from = p_source then
    perform private.log_access(v, 'admin', null,
      jsonb_build_object('fn', 'admin_set_team_source', 'from', v_from, 'to', p_source, 'changed', false), 0);
    return jsonb_build_object('ok', true, 'changed', false, 'from', v_from, 'source', p_source,
                              'team_source', v_from, 'people_changed', 0, 'leads_changing', 0,
                              'applied', 0, 'remaining', private.teams_remaining());
  end if;

  if p_source = 'pod' then
    if not exists (select 1 from private.sync_state s
                    where s.lane = 'facts' and s.source = 'pod_mapping'
                      and private.team_time(s.detail -> 'last_good_at') is not null) then
      raise exception 'invalid_state' using errcode = '55000', detail = 'mapping_not_loaded';
    end if;
    if exists (select 1 from private.pods_in_use() u
                where not exists (select 1 from private.pod_leader pl where pl.pod_key = u.pod_key)) then
      raise exception 'invalid_state' using errcode = '55000', detail = 'pods_undecided';
    end if;
  end if;

  v_preview := private.teams_changing(p_source);
  if v_preview <> p_expect_leads then
    raise exception 'invalid_state' using errcode = '55000', detail = 'preview_stale';
  end if;

  insert into private.app_flag as f (name, value, updated_at) values ('team_source', to_jsonb(p_source), now())
  on conflict (name) do update set value = excluded.value, updated_at = excluded.updated_at;
  v_people := private.apply_person_teams();
  v_leads := private.apply_lead_teams(v_batch);
  v_total := (v_leads ->> 'total')::bigint;
  if v_total <> v_preview then
    raise exception 'invalid_state' using errcode = '55000', detail = 'preview_mismatch';
  end if;
  perform private.note_team_apply((v_leads ->> 'remaining')::bigint, v.email);

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_set_team_source', 'from', v_from, 'to', p_source, 'changed', true,
                       'leads_changing', v_total, 'applied', v_leads -> 'applied',
                       'remaining', v_leads -> 'remaining'),
    (v_leads ->> 'applied')::integer);
  return jsonb_build_object('ok', true, 'changed', true, 'from', v_from, 'source', p_source,
                            'team_source', p_source, 'people_changed', v_people, 'leads_changing', v_total,
                            'applied', v_leads -> 'applied', 'remaining', v_leads -> 'remaining');
end
$$;

-- ---------------------------------------------------------------------------
-- api.admin_apply_teams: move the next batch of leads to their team manager. Admin only.
-- ---------------------------------------------------------------------------
-- Idempotent: refreshes the people's teams for the current switch, then moves at most p_batch
-- (500 to 20000, default 5000) leads in lead_id order. Returns {applied, remaining}; the Admin
-- page calls it until remaining is 0.
create function api.admin_apply_teams(p_batch integer default 5000)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_batch integer;
  v_out   jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin']);
  perform private.require_writable();

  v_batch := least(greatest(coalesce(p_batch, 5000), 500), 20000);
  perform private.teams_lock_or_busy();
  v_out := private.apply_teams(v_batch, v.email);

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_apply_teams', 'team_source', v_out -> 'team_source',
                       'applied', v_out -> 'applied', 'remaining', v_out -> 'remaining'),
    (v_out ->> 'applied')::integer);
  return jsonb_build_object('ok', true, 'team_source', v_out -> 'team_source',
                            'people_changed', v_out -> 'people_changed',
                            'applied', v_out -> 'applied', 'remaining', v_out -> 'remaining');
end
$$;

-- ---------------------------------------------------------------------------
-- api.me: as in 20261203000700, with the team values in pod mode
-- ---------------------------------------------------------------------------
-- HR mode: pod, manager and reports exactly as before; leads_pods []. Pod mode: pod is the team
-- pod (else the HR pod), manager the team manager, reports the active people whose team
-- manager is the caller, leads_pods the pods the caller is the confirmed leader of. New keys
-- team_source and leads_pods.
create or replace function api.me()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v            private.access_ctx;
  v_name       text;
  v_email      text;
  v_mgr_id     bigint;
  v_mgr_name   text;
  v_reports    bigint;
  v_leads      bigint;
  v_maint      boolean;
  v_source     text;
  v_pod        text;
  v_leads_pods jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'me');

  v_source := private.team_source();
  select p.name, p.email into v_name, v_email from private.person p where p.person_id = v.person_id;
  if v_source = 'pod' then
    select coalesce(p.team_pod, p.pod), m.person_id, m.name into v_pod, v_mgr_id, v_mgr_name
    from private.person p
    left join private.person m on m.person_id = p.team_manager_id
    where p.person_id = v.person_id;
    select count(*) into v_reports
    from private.person r
    where r.is_active and v.person_id is not null and r.team_manager_id = v.person_id;
    select coalesce(jsonb_agg(pl.pod order by pl.pod), '[]'::jsonb) into v_leads_pods
    from private.pod_leader pl
    where pl.decision = 'leader' and pl.leader_person_id = v.person_id;
  else
    v_pod := v.pod;
    select m.person_id, m.name into v_mgr_id, v_mgr_name
    from private.person p
    join private.person m on m.email = p.manager_email
    where p.person_id = v.person_id;
    select count(*) into v_reports
    from private.person r
    where r.is_active and v_email is not null and r.manager_email = v_email;
    v_leads_pods := '[]'::jsonb;
  end if;
  select count(*) into v_leads from private.lead l where private.in_scope(l, v);
  select coalesce(bool_or(f.value = 'true'::jsonb), false) into v_maint
  from private.app_flag f where f.name = 'maintenance';

  return jsonb_build_object(
    'user_id', v.user_id,
    'email', v.email,
    'person_id', v.person_id,
    'name', v_name,
    'role', v.app_role,
    'pod', v_pod,
    'manager', case when v_mgr_id is not null
                    then jsonb_build_object('person_id', v_mgr_id, 'name', v_mgr_name) end,
    'reports', v_reports,
    'scope', case v.app_role when 'pa' then 'own' when 'manager' then 'team' else 'all' end,
    'leads_in_scope', v_leads,
    'maintenance', v_maint,
    'today', private.today_ist(),
    'team_source', v_source,
    'leads_pods', v_leads_pods);
end
$$;

-- ---------------------------------------------------------------------------
-- api.lead_filter_options: as in 20261208001500; a PA's pod is coalesce(team_pod, pod), the pod of
-- the leads they own (the same value as before in HR mode, where team_pod is null)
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
      select jsonb_agg(jsonb_build_object('person_id', o.owner_person_id, 'name', pe.name, 'pod', coalesce(pe.team_pod, pe.pod),
                                          'leads', o.n)
                       order by pe.name, o.owner_person_id)
      from by_owner o
      join private.person pe on pe.person_id = o.owner_person_id), '[]'::jsonb) end)
  into v_out;

  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- api.home_breakdown: as in 20261208001500; a PA row's pod is coalesce(team_pod, pod)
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
               'person_id', x.owner_person_id, 'name', pe.name, 'pod', coalesce(pe.team_pod, pe.pod),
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
-- api.admin_list_people: as in 20261203000700, plus the team and mapping fields
-- ---------------------------------------------------------------------------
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
        'team_pod', p.team_pod,
        'team_manager_id', p.team_manager_id,
        'team_manager_name', (select tm.name from private.person tm where tm.person_id = p.team_manager_id),
        'team_from', p.team_from,
        'mapped_pod', p.mapped_pod,
        'map_state', p.map_state,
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
-- worker.access_check: as in 20261204000800; in pod mode (the flag read directly, not through
-- private.team_source) an active HR person's expected leads are written out from the pod rule,
-- not through team_rows, team_manager_id or manager_person_id, so a fault in any of those shows
-- as a difference
-- ---------------------------------------------------------------------------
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
    elsif v_has_hr and exists (select 1 from private.app_flag f
                                where f.name = 'team_source' and f.value = '"pod"'::jsonb) then
      -- pod mode: own leads, and, while the person is a manager in HR (level L4 or L5, or the HR
      -- role Manager), the leads owned by the members of every pod they are the confirmed leader
      -- of (team pod: the mapped pod, else the HR pod), never themselves
      select count(*) into v_expected
      from private.lead l
      where l.removed_at is null
        and (l.owner_person_id = v_person.person_id
             or (upper(v_person.level) in ('L4', 'L5') or lower(v_person.role_hr) = 'manager')
             and l.owner_person_id in (
               select r.person_id from private.person r
               join private.pod_leader pl
                 on pl.pod_key = lower(btrim(regexp_replace(coalesce(r.mapped_pod, r.pod), '\s+', ' ', 'g')))
               where pl.decision = 'leader' and pl.leader_person_id = v_person.person_id
                 and r.person_id <> v_person.person_id));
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

-- ---------------------------------------------------------------------------
-- Grants
-- ---------------------------------------------------------------------------

revoke all on function private.pod_key(text) from public, anon, authenticated, service_role;
revoke all on function private.team_source() from public, anon, authenticated, service_role;
revoke all on function private.leads_a_team(private.person) from public, anon, authenticated, service_role;
revoke all on function private.team_rows(text) from public, anon, authenticated, service_role;
revoke all on function private.apply_person_teams() from public, anon, authenticated, service_role;
revoke all on function private.teams_remaining() from public, anon, authenticated, service_role;
revoke all on function private.teams_changing(text) from public, anon, authenticated, service_role;
revoke all on function private.apply_lead_teams(integer) from public, anon, authenticated, service_role;
revoke all on function private.note_team_apply(bigint, text) from public, anon, authenticated, service_role;
revoke all on function private.apply_teams(integer, text) from public, anon, authenticated, service_role;
revoke all on function private.teams_lock_or_busy() from public, anon, authenticated, service_role;
revoke all on function private.lead_team_guard() from public, anon, authenticated, service_role;
revoke all on function private.lead_team_guard_inserted() from public, anon, authenticated, service_role;
revoke all on function private.pods_in_use() from public, anon, authenticated, service_role;
revoke all on function private.pod_proposals(text[]) from public, anon, authenticated, service_role;
revoke all on function private.team_preview(text) from public, anon, authenticated, service_role;
revoke all on function private.team_count(jsonb) from public, anon, authenticated, service_role;
revoke all on function private.team_time(jsonb) from public, anon, authenticated, service_role;

revoke all on function worker.lock_teams() from public, anon, authenticated, service_role;
revoke all on function worker.apply_person_teams() from public, anon, authenticated, service_role;
grant execute on function worker.lock_teams() to hub_worker;
grant execute on function worker.apply_person_teams() to hub_worker;

revoke all on function api.admin_teams() from public, anon, service_role;
revoke all on function api.admin_decide_pod(text, text, bigint) from public, anon, service_role;
revoke all on function api.admin_set_team_source(text, integer, integer) from public, anon, service_role;
revoke all on function api.admin_apply_teams(integer) from public, anon, service_role;
grant execute on function api.admin_teams() to authenticated;
grant execute on function api.admin_decide_pod(text, text, bigint) to authenticated;
grant execute on function api.admin_set_team_source(text, integer, integer) to authenticated;
grant execute on function api.admin_apply_teams(integer) to authenticated;

-- ---------------------------------------------------------------------------
-- Fill every person's team for HR mode (today's managers). No lead is rewritten: if a lead were
-- out of step today, its access must not change silently; the notice and the Ops page say so.
-- ---------------------------------------------------------------------------

select private.apply_person_teams();

do $$
begin
  raise notice 'teams: % leads out of step in hr mode (expected 0)',
    private.team_preview('hr') ->> 'leads_changing';
end
$$;

reset role;
