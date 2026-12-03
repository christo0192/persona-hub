-- The app's data-age line follows the worker's facts schedule (HUB_FACTS_AT) instead of assuming
-- an hourly sync.
--
--   api.data_freshness()   Before: facts_level was amber when the last good facts run was over
--                          120 minutes old and red over 360 minutes (or never), which fits an
--                          hourly sync only: with runs three hours apart the line turned amber for
--                          about an hour in every gap.
--                          Now: the limit comes from the worker. At start-up and whenever the
--                          stored value differs, the worker writes its facts schedule to
--                          private.sync_state, lane 'facts', source 'schedule':
--                          detail = {facts_max_age_s, times}, where facts_max_age_s is the
--                          facts_stale limit /healthz uses (the longest gap between the facts
--                          times plus one hour, or HUB_HEALTH_FACTS_MAX_AGE_S) and times the IST
--                          times HH:MM. Amber when the facts are older than that limit; red when
--                          older than twice the limit or 6 hours, whichever is longer, or never
--                          loaded. The limit is taken only when it is a JSON number from 1800 (30
--                          minutes) to 43200 (12 hours), so a typo cannot hide stale data for a
--                          day; no row, no key, anything else: 120 and 360 minutes exactly as
--                          before. An hourly schedule records 7200 and gets the same 120 and 360.
--
-- The comparison is the one before: the age in whole minutes (facts_age_minutes, rounded) against
-- the limit in minutes. The result keys and their types are unchanged; no key is added (the line
-- needs no schedule detail: it shows the time of the last refresh). Owner, security definer,
-- search_path, volatility, rate limit ('fresh'), no access log and the grants stay as they were
-- (create or replace keeps owner and grants). db/tests/test_freshness_follows_schedule.py checks
-- that the rule is the only change. No table, index or grant changes.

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
  v_recorded    jsonb;
  v_limit       numeric;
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

  -- The facts_stale limit the worker recorded for its facts times, in seconds; taken only from
  -- 1800 to 43200 (30 minutes to 12 hours), otherwise 120 minutes as before.
  v_limit := 120;
  select s.detail -> 'facts_max_age_s' into v_recorded
  from private.sync_state s where s.lane = 'facts' and s.source = 'schedule';
  if jsonb_typeof(v_recorded) = 'number' then
    if v_recorded::numeric >= 1800 and v_recorded::numeric <= 43200 then
      v_limit := v_recorded::numeric / 60;
    end if;
  end if;

  return jsonb_build_object(
    'server_time', now(),
    'today', private.today_ist(),
    'facts_as_of', v_facts_ok,
    'facts_age_minutes', v_age,
    'facts_level', case
                     when v_facts_ok is null or v_age > greatest(2 * v_limit, 360) then 'red'
                     when v_age > v_limit then 'amber'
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
