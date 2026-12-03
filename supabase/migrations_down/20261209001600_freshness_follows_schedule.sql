-- Down for 20261209001600_freshness_follows_schedule: puts back api.data_freshness as
-- 20261202000400 created it (amber over 120 minutes, red over 360 or never), text unchanged.
-- create or replace keeps the owner and the grants. The worker's sync_state row 'facts' /
-- 'schedule' stays; nothing reads it then.

set role hub_api;

create or replace function api.data_freshness()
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

reset role;
