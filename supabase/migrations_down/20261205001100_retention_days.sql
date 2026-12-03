-- Down for 20261205001100_retention_days: the retention prune without an argument again, as
-- 20261204001000 left it (access log kept a fixed 90 days), with the same grants.

set role hub_api;

drop function worker.prune_retention(integer);

create function worker.prune_retention()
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
  v_audit   bigint;
begin
  delete from private.rate_counter c where c.minute < now() - interval '2 days';
  get diagnostics v_rate = row_count;
  delete from private.access_log a where a.at < now() - interval '90 days';
  get diagnostics v_log = row_count;
  delete from private.lead_insight_history h where h.superseded_at < now() - interval '30 days';
  get diagnostics v_history = row_count;
  delete from private.quality_audit q where q.audited_at < now() - interval '90 days';
  get diagnostics v_audit = row_count;
  return jsonb_build_object('rate_counter', v_rate, 'access_log', v_log, 'lead_insight_history', v_history,
                            'quality_audit', v_audit);
end
$$;

revoke all on function worker.prune_retention() from public, anon, authenticated, service_role;
grant execute on function worker.prune_retention() to hub_worker;

comment on column private.call.call_no is null;

reset role;
