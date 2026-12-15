-- Down for 20261224003100_retire_analysed: refuses while any lead removed WITH its analysis has a
-- removal record (those records are the only list of archived leads that need a restore when they
-- come back). Otherwise drops the new worker functions, the erasure trigger, the text-free exchanges
-- and the new columns of private.lead_retired, and puts back the earlier worker.retire_leads,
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
drop function worker.retired_units(date);
drop function worker.retired_persona_counts();
drop function worker.restore_lead_analysis(text, jsonb, text);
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

create or replace function worker.retire_leads(p_ids text[], p_opts jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v         record;
  v_ids     text[];
  v_present bigint;
  v_locked  text[];
  v_retire  text[];
  v_refused bigint;
  v_kept    bigint;
  v_india   bigint;
  v_retired bigint;
begin
  -- read at every lock wait, so it bounds the waits below; the running statement's time limit
  -- is the caller's statement_timeout (setting one here would not apply to this statement)
  perform pg_catalog.set_config('lock_timeout', '5s', true);
  select * into v from private.retention_opts(p_opts);
  if p_ids is null or cardinality(p_ids) > 2000
     or exists (select 1 from unnest(p_ids) as u (id) where u.id is null or u.id !~ '^[A-Za-z0-9_-]{1,64}$') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_ids';
  end if;
  v_ids := array(select distinct u.id from unnest(p_ids) as u (id));

  -- one retention writer at a time
  perform pg_catalog.pg_advisory_xact_lock(18499, 31);
  if private.retention_held() then
    return jsonb_build_object('held', true, 'asked', cardinality(v_ids), 'retired', 0);
  end if;

  select count(*) into v_present from private.lead l where l.lead_id = any(v_ids);
  v_locked := array(select l.lead_id from private.lead l where l.lead_id = any(v_ids)
                     order by l.lead_id for update of l skip locked);

  -- the rule again, now, on the rows this transaction holds
  select coalesce(array_agg(s.lead_id) filter (where s.keep_reason is null and not s.analysed), '{}'),
         count(*) filter (where s.keep_reason is null and s.analysed),
         count(*) filter (where s.keep_reason is not null)
    into v_retire, v_refused, v_kept
    from private.retention_scan(v_locked, private.today_ist(), v.months, v.quiet, v.grace, v.keep_enrolled) s;

  insert into private.lead_retired (lead_id) select unnest(v_retire) on conflict (lead_id) do nothing;
  delete from private.india_lead_id i where i.lead_id = any(v_retire);
  get diagnostics v_india = row_count;
  delete from private.lead l where l.lead_id = any(v_retire);
  get diagnostics v_retired = row_count;

  return jsonb_build_object(
    'held', false,
    'asked', cardinality(v_ids),
    'missing', cardinality(v_ids) - v_present,
    'locked_elsewhere', v_present - cardinality(v_locked),
    'kept', v_kept,
    'refused_analysed', v_refused,
    'retired', v_retired,
    'india_ids_deleted', v_india);
end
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
