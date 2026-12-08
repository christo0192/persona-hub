-- The record of seen transcripts (private.transcript_seen) stays small: a nightly prune of the rows
-- that can never matter again (the hosted free plan has a hard 500 MB database limit).
--
--   worker.prune_seen(p_keep_days integer)
--       Called by the worker's nightly prune_history step, after the late-transcript sweep and the
--       re-check of open rows. Two deletes, returned as counts:
--
--       useless   closed rows whose reason is not_india_or_unknown, lead_not_loaded,
--                 call_not_loaded or starts with transcript_status_, closed more than one day
--                 ago. The nightly sweep records only rows whose lead is loaded, whose status is
--                 completed and whose call row exists (or whose call is recent), so it does not
--                 record such a row again while it stays useless, and records it fresh when that
--                 changes. The 5-minute poll reads 48 hours of partitions only.
--       old       every other final row (closed, not_eligible, job_created) whose source call time
--                 (first_seen_at when that is null) is older than p_keep_days days. The worker
--                 passes HUB_SWEEP_DAYS + 15, never under 30, so a row outlives the sweep window
--                 and the sweep cannot meet it again.
--
--       Neither delete touches an open row (pending_lead, waiting_qualification), a row closed in
--       the last day (the Ops page lists the last 24 hours of closures), or a row whose analysis
--       job can still run (queued, delayed, running: the job runner reads the row's lead id and
--       source call time to fetch the text) or finished in the last 61 days (the Ops page's 7-day
--       timings and the weekly quality audit, whose look-back is at most 60 days, read it). The
--       analysis job itself is never deleted, and its key (call_id, transcript_id) is unique, so
--       even a row recorded again could never queue its call a second time.
--
--       p_keep_days is bounded to 30 to 500; anything else (null included) raises
--       invalid_argument (22023) and deletes nothing.
--
-- Security definer as hub_api with an empty search path; executable by hub_worker only (never
-- public, anon, authenticated or service_role), as worker.prune_retention. No table, index or
-- other grant changes.

set role hub_api;

create function worker.prune_seen(p_keep_days integer)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_useless bigint;
  v_old     bigint;
begin
  if p_keep_days is null or p_keep_days < 30 or p_keep_days > 500 then
    raise exception 'invalid_argument' using errcode = '22023',
      detail = 'seen-row keep days must be from 30 to 500';
  end if;

  delete from private.transcript_seen t
   where t.state = 'closed'
     and (t.reason in ('not_india_or_unknown', 'lead_not_loaded', 'call_not_loaded')
          or starts_with(t.reason, 'transcript_status_'))
     and t.closed_at < now() - interval '1 day'
     and not exists (
           select 1 from private.analysis_job j
            where j.call_id = t.call_id and j.transcript_id = t.transcript_id
              and (j.state in ('queued', 'delayed', 'running') or j.finished_at >= now() - interval '61 days'));
  get diagnostics v_useless = row_count;

  delete from private.transcript_seen t
   where t.state in ('closed', 'not_eligible', 'job_created')
     and coalesce(t.source_call_at, t.first_seen_at) < now() - make_interval(days => p_keep_days)
     and (t.closed_at is null or t.closed_at < now() - interval '1 day')
     and not exists (
           select 1 from private.analysis_job j
            where j.call_id = t.call_id and j.transcript_id = t.transcript_id
              and (j.state in ('queued', 'delayed', 'running') or j.finished_at >= now() - interval '61 days'));
  get diagnostics v_old = row_count;

  return jsonb_build_object('useless', v_useless, 'old', v_old, 'keep_days', p_keep_days);
end
$$;

comment on function worker.prune_seen(integer) is
  'Nightly prune of private.transcript_seen (worker only): closed rows that can never matter again '
  '(not_india_or_unknown, lead_not_loaded, call_not_loaded, transcript_status_*) a day after closing, '
  'and other final rows whose source call time is older than p_keep_days (30 to 500). Never an open '
  'row, a row closed in the last day, or a row whose analysis job can still run or finished in the '
  'last 61 days. Returns the deleted row counts.';

revoke all on function worker.prune_seen(integer) from public, anon, authenticated, service_role;
grant execute on function worker.prune_seen(integer) to hub_worker;

reset role;
