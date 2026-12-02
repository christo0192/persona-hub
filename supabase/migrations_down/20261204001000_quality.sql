-- Down for 20261204001000_quality: the retention prune as 20261202000600 created it, then the
-- audit view and table.

set role hub_api;

create or replace function worker.prune_retention()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_rate    bigint;
  v_log     bigint;
  v_history bigint;
begin
  delete from private.rate_counter c where c.minute < now() - interval '2 days';
  get diagnostics v_rate = row_count;
  delete from private.access_log a where a.at < now() - interval '90 days';
  get diagnostics v_log = row_count;
  delete from private.lead_insight_history h where h.superseded_at < now() - interval '30 days';
  get diagnostics v_history = row_count;
  return jsonb_build_object('rate_counter', v_rate, 'access_log', v_log, 'lead_insight_history', v_history);
end
$$;

revoke all on function worker.prune_retention() from public, anon, authenticated, service_role;
grant execute on function worker.prune_retention() to hub_worker;

drop view worker.quality_audit;
drop table private.quality_audit;

reset role;
