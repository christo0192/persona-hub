-- Keep only working leads: the rule, and the nightly removal of quiet leads that were never
-- analysed (the hosted free plan has a hard 500 MB database limit).
--
-- A lead is WORKING on IST day d when any of these holds (M months back, Q quiet days):
--   * its entry date is unknown (kept: the safe default);
--   * its entry date is on or after the first of the month M months before d's month;
--   * its entry date is after d (a future-dated cycle);
--   * its last activity is on or after d - Q, where last activity is the latest IST day of its
--     last dial (lead.last_attempt_at), its latest stored call (call.started_at) and its sale date.
--
--   private.lead_is_working(p_entry date, p_last_activity date, p_at date, p_months integer,
--       p_quiet integer) returns boolean
--       The rule, on IST dates only. Immutable SQL without a search path of its own, so the
--       planner inlines it into the set-based scan below; it uses pg_catalog functions only. The
--       worker's facts sync has the same rule in Python (hub_worker.retention.rule) and a database
--       test runs both on one table of cases.
--
--   private.retention_scan(p_ids text[], p_at date, p_months, p_quiet, p_grace, p_keep_enrolled)
--       One set-based pass over the given leads (anti-joins and one grouped max over the calls,
--       never a query per lead). For each lead: its entry date, whether it has any analysis row
--       (lead_insight, call_analysis, lead_item, lead_persona, promise, objection_exchange,
--       advisor_factor), the card's analysed_at, and why it must stay (keep_reason), the first
--       that applies:
--         null_entry       no entry date;
--         working          working today;
--         grace            working on today - p_grace (a month roll-over does not drop a whole
--                          cohort on the 1st);
--         enrolled         enrolled (p_keep_enrolled only);
--         user             a user entered something on the lead: a lead chat question
--                          (chat_request), a "Called" tick (call_list_done) or a promise mark
--                          (promise_mark); each is pruned by its own retention, after which the
--                          lead may go;
--         job              an analysis job of the lead is queued, delayed or running, or was
--                          created in the last p_quiet days;
--         open_transcript  a transcript_seen row of the lead is pending_lead or
--                          waiting_qualification (it would be stranded);
--         audit            a quality_audit row of the lead in the last 90 days (its history).
--       keep_reason null: the lead may be removed.
--
--   worker.retention_candidates(p_analysed boolean, p_limit integer, p_opts jsonb)
--       The removable leads with (p_analysed) or without analysis rows, oldest entry date first,
--       then lead id, at most p_limit (0 to 60000). p_opts = {months 2..6, quiet 30..180,
--       grace 0..31, keep_enrolled boolean}; any other value raises invalid_argument (22023).
--
--   worker.retention_preview(p_ids text[], p_opts jsonb) returns jsonb
--       Counts only, for the worker's dry run: the bytes of the given leads' rows per table
--       (sum of pg_column_size: row data of the listed tables only, no index), every stored lead
--       counted by keep reason and the removable ones by kind, the India ids with no lead row, the
--       removal records, and the hold flag.
--
--   worker.retire_leads(p_ids text[], p_opts jsonb) returns jsonb
--       Deletes one batch (at most 2000 ids) in the caller's transaction: lock_timeout 5 s for
--       every lock it waits for from then on (the statement's own time limit is the caller's
--       statement_timeout, set before the call), the retention advisory lock, the hold flag
--       (held: nothing deleted), the batch's lead rows locked FOR UPDATE SKIP LOCKED (a row
--       another transaction holds, for example one inserting a call, is skipped), the rule checked
--       again on the locked rows, then a removal record per lead (private.lead_retired), the leads'
--       India ids and the leads themselves are deleted (their per-lead rows cascade). A lead with
--       any analysis row is never deleted: it is counted as refused_analysed (normally 0, since
--       the candidates already leave those out). Returns counts only.
--
--   private.lead_retired (lead_id, retired_at)
--       One row per lead the nightly step removed, the id only. The facts sync reads it
--       (worker.retired_among) so that a removed lead that comes back is stored only with its whole
--       call history, and clears it (worker.clear_retired) when it stores the lead again. RLS on,
--       no policy, no grant: only these functions reach it.
--
--   worker.retired_among(p_ids text[]) returns setof text
--       The given ids (at most 10000) that have a removal record.
--
--   worker.clear_retired(p_ids text[]) returns integer
--       Deletes the removal records of the given ids (at most 10000); returns how many.
--
--   worker.prune_india_ids() returns jsonb
--       Deletes the India ids that have no lead row, under the same lock and hold flag. The facts
--       sync writes ids only for stored leads while retention is on, so this clears the rest. It
--       also deletes the removal records of erased leads (erasure_suppression), which never load
--       again, and of leads stored again by a path that does not clear them, so the records count
--       only leads still out.
--
--   private.app_flag retention_hold (false): set it to true to stop every retention delete at
--       once, with no deploy:  update private.app_flag set value = 'true' where name = 'retention_hold';
--
--   Index call_list_done (lead_id): every column that references private.lead or private.call
--       with on delete cascade leads an index, so the cascading deletes never scan a table. This
--       was the one missing (the call list's 7-day ticks: a small table).
--
-- The four private functions are executable by nobody but their owner. The six worker
-- functions are security definer as hub_api with an empty search path and executable by
-- hub_worker only. One new private table; no view or api function changes.

set role hub_api;

create index call_list_done_lead_id_idx on private.call_list_done (lead_id);

create table private.lead_retired (
  lead_id    text primary key check (lead_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  retired_at timestamptz not null default now()
);
alter table private.lead_retired enable row level security;
revoke all on private.lead_retired from public, anon, authenticated, service_role;

comment on table private.lead_retired is
  'Leads the nightly retention step removed, the id only. A removed lead that comes back is '
  'stored only with its whole call history; its row is deleted then. Reached only through '
  'worker.retired_among, worker.clear_retired, worker.retire_leads and worker.prune_india_ids.';

insert into private.app_flag (name, value) values ('retention_hold', 'false'::jsonb)
on conflict (name) do nothing;

-- ---------------------------------------------------------------------------
-- The rule
-- ---------------------------------------------------------------------------
create function private.lead_is_working(
  p_entry date, p_last_activity date, p_at date, p_months integer, p_quiet integer)
returns boolean
language sql
immutable
as $$
  select p_entry is null
      or p_entry >= (pg_catalog.make_date(extract(year from p_at)::integer, extract(month from p_at)::integer, 1)
                     - pg_catalog.make_interval(months => p_months))::date
      or p_entry > p_at
      or coalesce(p_last_activity >= p_at - p_quiet, false)
$$;

comment on function private.lead_is_working(date, date, date, integer, integer) is
  'Retention rule on IST dates: entry unknown, entry on or after the first of the month p_months '
  'before p_at, entry after p_at, or last activity on or after p_at - p_quiet.';

revoke all on function private.lead_is_working(date, date, date, integer, integer)
  from public, anon, authenticated, service_role;

-- the retention options, checked: {months 2..6, quiet 30..180, grace 0..31, keep_enrolled}
create function private.retention_opts(
  p_opts jsonb, out months integer, out quiet integer, out grace integer, out keep_enrolled boolean)
language plpgsql
immutable
set search_path = ''
as $$
begin
  if p_opts is null or jsonb_typeof(p_opts) is distinct from 'object'
     or jsonb_typeof(p_opts -> 'months') is distinct from 'number'
     or jsonb_typeof(p_opts -> 'quiet') is distinct from 'number'
     or jsonb_typeof(p_opts -> 'grace') is distinct from 'number'
     or jsonb_typeof(p_opts -> 'keep_enrolled') is distinct from 'boolean'
     or (p_opts ->> 'months') !~ '^[0-9]{1,3}$'
     or (p_opts ->> 'quiet') !~ '^[0-9]{1,3}$'
     or (p_opts ->> 'grace') !~ '^[0-9]{1,3}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_opts';
  end if;
  months := (p_opts ->> 'months')::integer;
  quiet := (p_opts ->> 'quiet')::integer;
  grace := (p_opts ->> 'grace')::integer;
  keep_enrolled := (p_opts ->> 'keep_enrolled')::boolean;
  if months not between 2 and 6 or quiet not between 30 and 180 or grace not between 0 and 31 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_opts out of bounds';
  end if;
end
$$;

revoke all on function private.retention_opts(jsonb) from public, anon, authenticated, service_role;

-- the hold flag: true stops every retention delete
create function private.retention_held()
returns boolean
language sql
stable
set search_path = ''
as $$
  select coalesce((select f.value = 'true'::jsonb from private.app_flag f where f.name = 'retention_hold'), false)
$$;

revoke all on function private.retention_held() from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- private.retention_scan: one set-based pass (see the header)
-- ---------------------------------------------------------------------------
create function private.retention_scan(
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

revoke all on function private.retention_scan(text[], date, integer, integer, integer, boolean)
  from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- worker.retention_candidates
-- ---------------------------------------------------------------------------
create function worker.retention_candidates(p_analysed boolean, p_limit integer, p_opts jsonb)
returns table (lead_id text, entry_date date, analysed_at timestamptz)
language plpgsql
stable
security definer
set search_path = ''
as $$
#variable_conflict use_column
declare
  v record;
begin
  select * into v from private.retention_opts(p_opts);
  if p_analysed is null or p_limit is null or p_limit < 0 or p_limit > 60000 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_analysed, p_limit';
  end if;
  return query
    select s.lead_id, s.entry_date, s.analysed_at
      from private.retention_scan(array(select l.lead_id from private.lead l), private.today_ist(),
                                  v.months, v.quiet, v.grace, v.keep_enrolled) s
     where s.keep_reason is null and s.analysed = p_analysed
     order by s.entry_date, s.lead_id
     limit p_limit;
end
$$;

comment on function worker.retention_candidates(boolean, integer, jsonb) is
  'Leads the retention rule lets go (worker only), with or without analysis rows, oldest entry '
  'date first. p_opts = {months 2..6, quiet 30..180, grace 0..31, keep_enrolled}.';

revoke all on function worker.retention_candidates(boolean, integer, jsonb)
  from public, anon, authenticated, service_role;
grant execute on function worker.retention_candidates(boolean, integer, jsonb) to hub_worker;

-- ---------------------------------------------------------------------------
-- worker.retention_preview: the dry run's counts
-- ---------------------------------------------------------------------------
create function worker.retention_preview(p_ids text[], p_opts jsonb)
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v       record;
  v_ids   text[];
  v_bytes jsonb;
  v_kept  jsonb;
  v_cand  jsonb;
  v_total bigint;
  v_orph  bigint;
begin
  select * into v from private.retention_opts(p_opts);
  if p_ids is null or cardinality(p_ids) > 60000 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_ids';
  end if;
  v_ids := array(select distinct u.id from unnest(p_ids) as u (id) where u.id is not null);

  select jsonb_build_object(
           'lead', (select coalesce(sum(pg_column_size(t.*)), 0) from private.lead t
                     where t.lead_id = any(v_ids)),
           'call', (select coalesce(sum(pg_column_size(t.*)), 0) from private.call t
                     where t.lead_id = any(v_ids)),
           'lead_dial', (select coalesce(sum(pg_column_size(t.*)), 0) from private.lead_dial t
                          where t.lead_id = any(v_ids)),
           'activity_event', (select coalesce(sum(pg_column_size(t.*)), 0) from private.activity_event t
                               where t.lead_id = any(v_ids)),
           'lead_signal', (select coalesce(sum(pg_column_size(t.*)), 0) from private.lead_signal t
                            where t.lead_id = any(v_ids)),
           'chat_tx_lead', (select coalesce(sum(pg_column_size(t.*)), 0) from private.chat_tx_lead t
                             where t.lead_id = any(v_ids)),
           'chat_tx_call', (select coalesce(sum(pg_column_size(t.*)), 0) from private.chat_tx_call t
                             where t.lead_id = any(v_ids)),
           'india_lead_id', (select coalesce(sum(pg_column_size(t.*)), 0) from private.india_lead_id t
                              where t.lead_id = any(v_ids)))
    into v_bytes;

  with s as (
    select * from private.retention_scan(array(select l.lead_id from private.lead l), private.today_ist(),
                                         v.months, v.quiet, v.grace, v.keep_enrolled)
  )
  select (select count(*) from s),
         (select coalesce(jsonb_object_agg(k.keep_reason, k.n), '{}'::jsonb)
            from (select s.keep_reason, count(*) as n from s where s.keep_reason is not null
                   group by s.keep_reason) k),
         jsonb_build_object(
           'unanalysed', (select count(*) from s where s.keep_reason is null and not s.analysed),
           'analysed', (select count(*) from s where s.keep_reason is null and s.analysed))
    into v_total, v_kept, v_cand;

  select count(*) into v_orph
    from private.india_lead_id i
   where not exists (select 1 from private.lead l where l.lead_id = i.lead_id);

  return jsonb_build_object(
    'leads', v_total,
    'kept', v_kept,
    'candidates', v_cand,
    'bytes', v_bytes,
    'orphan_india_ids', v_orph,
    'retired_records', (select count(*) from private.lead_retired),
    'held', private.retention_held());
end
$$;

comment on function worker.retention_preview(text[], jsonb) is
  'Counts for the retention dry run (worker only): bytes of the given leads'' rows per table, every '
  'lead by keep reason, the removable ones by kind, India ids with no lead, and the hold flag.';

revoke all on function worker.retention_preview(text[], jsonb) from public, anon, authenticated, service_role;
grant execute on function worker.retention_preview(text[], jsonb) to hub_worker;

-- ---------------------------------------------------------------------------
-- worker.retire_leads: one batch
-- ---------------------------------------------------------------------------
create function worker.retire_leads(p_ids text[], p_opts jsonb)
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

comment on function worker.retire_leads(text[], jsonb) is
  'Deletes one batch of quiet leads with no analysis rows (worker only): retention lock, hold flag, '
  'rows locked skip-locked, the rule checked again, then a removal record per lead, the leads and '
  'their India ids. Analysed ids are refused and counted. Counts only.';

revoke all on function worker.retire_leads(text[], jsonb) from public, anon, authenticated, service_role;
grant execute on function worker.retire_leads(text[], jsonb) to hub_worker;

-- ---------------------------------------------------------------------------
-- worker.prune_india_ids
-- ---------------------------------------------------------------------------
create function worker.prune_india_ids()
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

comment on function worker.prune_india_ids() is
  'Deletes the India ids that have no lead row and the removal records of erased or stored leads '
  '(worker only), under the retention lock and hold flag.';

revoke all on function worker.prune_india_ids() from public, anon, authenticated, service_role;
grant execute on function worker.prune_india_ids() to hub_worker;

-- ---------------------------------------------------------------------------
-- The removal records, for the facts sync
-- ---------------------------------------------------------------------------
create function worker.retired_among(p_ids text[])
returns setof text
language plpgsql
stable
security definer
set search_path = ''
as $$
begin
  if p_ids is null or cardinality(p_ids) > 10000 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_ids';
  end if;
  return query select r.lead_id from private.lead_retired r where r.lead_id = any(p_ids);
end
$$;

comment on function worker.retired_among(text[]) is
  'The given lead ids (at most 10000) that the nightly retention step removed (worker only).';

revoke all on function worker.retired_among(text[]) from public, anon, authenticated, service_role;
grant execute on function worker.retired_among(text[]) to hub_worker;

create function worker.clear_retired(p_ids text[])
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

revoke all on function worker.clear_retired(text[]) from public, anon, authenticated, service_role;
grant execute on function worker.clear_retired(text[]) to hub_worker;

reset role;
