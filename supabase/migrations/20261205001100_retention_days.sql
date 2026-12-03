-- Access-log retention as a parameter of the nightly prune (the hosted free plan has a 500 MB
-- database limit, and the access log grows with every read of the app).
--
--   worker.prune_retention(p_access_log_days integer default 90)
--       replaces worker.prune_retention(): the same four deletes as 20261204001000, with the
--       access log kept p_access_log_days days instead of a fixed 90. The worker passes
--       HUB_ACCESS_LOG_KEEP_DAYS (default 90). The value is bounded to 14 to 365 days, so a typo
--       cannot wipe the log; anything else (null included) raises invalid_argument (22023) and
--       deletes nothing. The other periods stay fixed: rate counters 2 days, replaced lead cards
--       30 days, quality audit rows 90 days.
--
-- The zero-argument function is dropped first, so no older signature lingers with other
-- behaviour: a call without an argument resolves to this function and keeps 90 days, exactly as
-- before. Security definer as hub_api with an empty search path; executable by hub_worker only
-- (never public, anon, authenticated or service_role).
--
-- With the nightly export off, access-log rows older than the setting are gone for good; the
-- export (app_export.py) appends every row it sends to BigQuery before the prune can reach it.
--
-- Also: a comment on private.call.call_no saying it ranks the STORED calls (the worker no longer
-- stores unanswered dials by default). No other object changes.

set role hub_api;

drop function worker.prune_retention();

create function worker.prune_retention(p_access_log_days integer default 90)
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
  if p_access_log_days is null or p_access_log_days < 14 or p_access_log_days > 365 then
    raise exception 'invalid_argument' using errcode = '22023',
      detail = 'access-log days must be from 14 to 365';
  end if;
  delete from private.rate_counter c where c.minute < now() - interval '2 days';
  get diagnostics v_rate = row_count;
  delete from private.access_log a where a.at < now() - make_interval(days => p_access_log_days);
  get diagnostics v_log = row_count;
  delete from private.lead_insight_history h where h.superseded_at < now() - interval '30 days';
  get diagnostics v_history = row_count;
  delete from private.quality_audit q where q.audited_at < now() - interval '90 days';
  get diagnostics v_audit = row_count;
  return jsonb_build_object('rate_counter', v_rate, 'access_log', v_log, 'lead_insight_history', v_history,
                            'quality_audit', v_audit);
end
$$;

comment on function worker.prune_retention(integer) is
  'Nightly retention prune (worker only): rate counters older than 2 days, access-log rows older than '
  'p_access_log_days (14 to 365, default 90), replaced lead cards older than 30 days, quality audit rows '
  'older than 90 days. Returns the deleted row counts.';

revoke all on function worker.prune_retention(integer) from public, anon, authenticated, service_role;
grant execute on function worker.prune_retention(integer) to hub_worker;

-- The worker stores only the calls worth a row by default (HUB_FACTS_CALLS_KEEP=talked: calls that
-- connected or lasted long enough; unanswered dials stay in the source), so call_no counts those.
comment on column private.call.call_no is
  'Rank of the call among the lead''s STORED calls by start time (worker sync/facts.py). With '
  'HUB_FACTS_CALLS_KEEP=talked (the default) unanswered dials are not stored and not counted.';

reset role;
