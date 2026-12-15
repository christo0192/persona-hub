-- Down for 20261224003100_retire_analysed: refuses while any lead removed WITH its analysis has a
-- removal record (those records are the only list of archived leads that need a restore when they
-- come back). Otherwise drops the new worker functions, the erasure trigger, the text-free exchanges
-- and the new columns of private.lead_retired, and puts back the earlier private.retention_scan,
-- worker.clear_retired and worker.prune_india_ids. Switch HUB_RETENTION_ANALYSED_MODE to off first.

set role hub_api;

do $$
begin
  if exists (select 1 from private.lead_retired r where r.content_digest is not null) then
    raise exception 'analysed removal records exist: restore or erase those leads before going down'
      using errcode = '55000';
  end if;
end
$$;

drop function worker.retired_counts(boolean);
drop function worker.restore_drop(text, boolean);
drop function worker.retired_units(date);
drop function worker.retired_persona_counts();
drop function worker.restore_lead_analysis(text, text);
drop function worker.restore_expire(integer);
drop function worker.restore_result(text, text, text);
drop function worker.restore_pending_among(text[]);
drop function worker.restore_record(text);
drop function worker.restore_pending_list(integer);
drop function worker.restore_mark_pending(text[]);
drop function worker.retire_analysed(text[], jsonb, jsonb);
drop function worker.retire_check(text[]);

drop trigger lead_retired_erased on private.erasure_suppression;
drop function private.retired_erase();

drop table private.retired_exchange;

drop index private.lead_retired_restore_idx;
alter table private.lead_retired
  drop constraint lead_retired_pending_asked,
  drop constraint lead_retired_analysed_whole,
  drop column restore_events_skipped,
  drop column restore_calls_missing,
  drop column restore_failed_at,
  drop column restore_error,
  drop column restore_tries,
  drop column restore_asked_at,
  drop column restore_state,
  drop column persona_method,
  drop column persona_suggested,
  drop column persona_code,
  drop column sale_date,
  drop column prior_customer,
  drop column enrolled,
  drop column removed,
  drop column db_digest,
  drop column content_digest,
  drop column analysed_at,
  drop column archived_at;

comment on table private.lead_retired is
  'Leads the nightly retention step removed, the id only. A removed lead that comes back is '
  'stored only with its whole call history; its row is deleted then. Reached only through '
  'worker.retired_among, worker.clear_retired, worker.retire_leads and worker.prune_india_ids.';

create or replace function private.retention_scan(
  p_ids text[], p_at date, p_months integer, p_quiet integer, p_grace integer, p_keep_enrolled boolean)
returns table (lead_id text, entry_date date, analysed boolean, analysed_at timestamptz, keep_reason text)
language sql
stable
set search_path = ''
as $$
  with ids as (
    select distinct u.id as lead_id from unnest(p_ids) as u (id) where u.id is not null
  ),
  last_call as (
    select c.lead_id, max(c.started_at) as at
      from private.call c join ids on ids.lead_id = c.lead_id
     group by c.lead_id
  ),
  jobs as (
    select distinct j.lead_id
      from private.analysis_job j join ids on ids.lead_id = j.lead_id
     where j.state in ('queued', 'delayed', 'running')
        or j.created_at >= now() - make_interval(days => p_quiet)
  ),
  open_seen as (
    select distinct t.hubspot_id as lead_id
      from private.transcript_seen t join ids on ids.lead_id = t.hubspot_id
     where t.state in ('pending_lead', 'waiting_qualification')
  ),
  entered as (
              select x.lead_id from private.chat_request x   join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.call_list_done x join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.promise_mark x   join ids on ids.lead_id = x.lead_id
  ),
  audits as (
    select distinct a.lead_id
      from private.quality_audit a join ids on ids.lead_id = a.lead_id
     where a.audited_at >= now() - interval '90 days'
  ),
  analysed as (
              select x.lead_id from private.lead_insight x       join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.call_analysis x      join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.lead_item x          join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.lead_persona x       join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.promise x            join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.objection_exchange x join ids on ids.lead_id = x.lead_id
    union     select x.lead_id from private.advisor_factor x     join ids on ids.lead_id = x.lead_id
  )
  select l.lead_id,
         l.entry_date,
         an.lead_id is not null,
         li.analysed_at,
         case
           when l.entry_date is null then 'null_entry'
           when private.lead_is_working(l.entry_date, d.last_day, p_at, p_months, p_quiet) then 'working'
           when private.lead_is_working(l.entry_date, d.last_day, p_at - p_grace, p_months, p_quiet) then 'grace'
           when p_keep_enrolled and (l.enrolled or l.stage = 'enrolled') then 'enrolled'
           when u.lead_id is not null then 'user'
           when j.lead_id is not null then 'job'
           when t.lead_id is not null then 'open_transcript'
           when a.lead_id is not null then 'audit'
         end
    from ids
    join private.lead l on l.lead_id = ids.lead_id
    left join last_call lc on lc.lead_id = l.lead_id
    left join entered u on u.lead_id = l.lead_id
    left join jobs j on j.lead_id = l.lead_id
    left join open_seen t on t.lead_id = l.lead_id
    left join audits a on a.lead_id = l.lead_id
    left join analysed an on an.lead_id = l.lead_id
    left join private.lead_insight li on li.lead_id = l.lead_id
    cross join lateral (
      select greatest((l.last_attempt_at at time zone 'Asia/Kolkata')::date,
                      (lc.at at time zone 'Asia/Kolkata')::date,
                      l.sale_date) as last_day) d
$$;

create or replace function worker.clear_retired(p_ids text[])
returns integer
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n integer;
begin
  if p_ids is null or cardinality(p_ids) > 10000 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_ids';
  end if;
  delete from private.lead_retired r where r.lead_id = any(p_ids);
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

comment on function worker.clear_retired(text[]) is
  'Deletes the removal records of the given lead ids (at most 10000), once the facts sync stored '
  'them again with their whole call history (worker only). Returns how many.';

create or replace function worker.prune_india_ids()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_deleted bigint;
  v_erased  bigint;
  v_stored  bigint;
begin
  perform pg_catalog.set_config('lock_timeout', '5s', true);
  perform pg_catalog.pg_advisory_xact_lock(18499, 31);
  if private.retention_held() then
    return jsonb_build_object('held', true, 'deleted', 0, 'retired_erased', 0, 'retired_stored', 0);
  end if;
  delete from private.india_lead_id i
   where not exists (select 1 from private.lead l where l.lead_id = i.lead_id);
  get diagnostics v_deleted = row_count;
  delete from private.lead_retired r
   where exists (select 1 from private.erasure_suppression s where s.lead_id = r.lead_id);
  get diagnostics v_erased = row_count;
  -- a lead stored again by a path that does not clear its record (the backfill loader, say)
  delete from private.lead_retired r
   where exists (select 1 from private.lead l where l.lead_id = r.lead_id);
  get diagnostics v_stored = row_count;
  return jsonb_build_object('held', false, 'deleted', v_deleted, 'retired_erased', v_erased,
                            'retired_stored', v_stored);
end
$$;

reset role;
