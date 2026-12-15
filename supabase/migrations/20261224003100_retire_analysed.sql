-- Removing quiet leads that WERE analysed, once the warehouse archive provably holds their current
-- analysis, and putting that analysis back when such a lead comes back.
--
--   private.lead_retired gains, for a lead removed WITH its analysis (an "analysed removal
--   record"; the columns stay null for a lead removed without one):
--     archived_at, analysed_at, content_digest, db_digest   the archive mark at removal: the load
--         time (the warehouse day partition), the card's analysed_at, the SHA-256 of the canonical
--         document text the warehouse holds and the database's own digest of that document;
--     removed, enrolled, prior_customer, sale_date, persona_code, persona_suggested, persona_method
--         what the nightly persona and approach figures need, frozen at removal (no text);
--     restore_state (null, pending, failed, partial), restore_asked_at, restore_tries,
--     restore_error, restore_failed_at, restore_calls_missing, restore_events_skipped   the restore
--     of a lead that came back. partial: restored, but not exactly (calls missing, events skipped);
--     the record is kept with what was left out, never re-tried, and replaced when the lead is
--     removed again with a new proof. A lead whose record is pending or failed is kept by the
--     retention rule (keep reason `restore`), so such a record is never overwritten or reset.
--
--   private.retired_exchange (lead_id, exchange_id, objection_theme, approach_code, outcome,
--       has_reply, before_sale, raised_at)
--       The removed lead's objection exchanges WITHOUT any text, for the approach figures. Cascades
--       with its removal record. RLS on, no policy, no grant.
--
--   private.retention_scan gains the keep reason `restore` (first): the lead has a removal record
--   whose restore is pending or failed.
--
--   worker.retire_check(p_ids text[]) returns table (lead_id, archived_at, content_digest, current)
--       For each given stored lead (at most 2000): its archive mark (null when none) and whether the
--       mark is the lead's current document (the mark's database digest equals the digest of the
--       document now). Read only; the worker asks the warehouse to prove only the current ones.
--
--   worker.retire_analysed(p_ids text[], p_proofs jsonb, p_opts jsonb) returns jsonb
--       Deletes one batch (at most 2000) of quiet ANALYSED leads in the caller's transaction, the
--       one path that deletes analysed rows: lock_timeout 5 s, the retention advisory lock, the hold
--       flag, the lead rows locked FOR UPDATE SKIP LOCKED, then EVERY existing row of the tables the
--       document is built from and of the archive mark (lead_insight, lead_persona, call,
--       call_analysis, lead_item, objection_exchange, advisor_factor, promise, promise_mark, the
--       persona-change activity_event rows, lead_archive_mark) locked FOR UPDATE SKIP LOCKED; a lead
--       with any such row held by another transaction is left (locked_elsewhere). From then on no
--       write can change the document before this transaction ends: an update or delete of a
--       locked row waits and then finds it gone; an insert into a table keyed to the lead (and so
--       a chat question or a call-list tick) waits on the lead row, and a promise mark on its
--       promise row, and then fails its foreign key. Only after those locks are the rule and every
--       keep reason checked again, and then, for each lead, all of: a proof entry ({lead_id,
--       digest}, the digest the warehouse row hashes to) equal to the mark's content_digest, and the
--       mark's database digest equal to the digest of the lead's document NOW. The statement that
--       writes the removal record and the delete itself each assert that last equality again (a
--       mismatch at the delete raises serialization_failure: nothing of the batch stays). Leads not
--       proven, changed since their mark, kept, or without analysis are counted and left. Counts
--       only.
--
--   worker.restore_mark_pending(p_ids text[]) returns integer
--       The facts sync, in its write transaction, for the leads it stored again: an analysed removal
--       record with no restore state becomes pending (restore_asked_at now). Returns how many.
--
--   worker.restore_pending_list(p_limit integer) returns table (lead_id, archived_at,
--       content_digest, restore_tries, restore_asked_at)
--       The pending restores of stored leads, fewest tries first, then oldest asked, at most p_limit
--       (1 to 1000): a lead that keeps failing never blocks the others.
--
--   worker.restore_record(p_lead_id text) returns table (lead_id, archived_at, content_digest,
--       restore_state)
--       The record of one stored lead whose restore is pending, failed or partial (the manual
--       command; it does nothing for a partial one).
--
--   worker.restore_pending_among(p_ids text[]) returns setof text
--       The given ids (at most 10000) with a pending restore: the poller holds their transcripts.
--
--   worker.restore_lead_analysis(p_lead_id text, p_text text) returns jsonb
--       Puts one lead's archived analysis back, atomically, under the retention advisory lock, from
--       the canonical document text: its SHA-256 must equal the record's content digest
--       (digest_mismatch), checked before the text is parsed. It refuses, writing nothing
--       ({restored: false, error}), when the lead has no analysed record (no_record), its restore is
--       neither pending nor failed (not_pending), the document does not name this lead or lacks its
--       arrays (bad_doc; the schema version is the worker's to check), the lead is not stored
--       (lead_missing) or under erasure (erased), or the lead already has any analysis row
--       (conflict). Otherwise it inserts lead_insight, lead_persona, the latest call_analysis of each
--       call that has a call row of this lead (the others are counted calls_missing; the lead_signal
--       trigger runs as for a new analysis), sets a call's transcript id, transcript source and ready
--       state only when the call holds no other transcript and is still logged or waiting for one,
--       or already holds the archived transcript (anything newer is left: calls_kept), inserts
--       lead_item, objection_exchange, advisor_factor, promise and the persona-change events, writes
--       the archive mark back (the record's) and returns counts per table and `exact`: the restored
--       document's database digest equals the one at removal. Exact: the record and its text-free
--       exchanges are deleted. Not exact: the record stays as `partial` with what was left out.
--       Not restorable, on purpose: older call_analysis versions, the card history, a promise mark
--       (who marked it is not archived: counted marks_dropped; a lead with a mark is never
--       removed), and the event's actor (never set by the analysis).
--
--   worker.restore_result(p_lead_id text, p_state text, p_error text) returns boolean
--       pending: one more try counted (a read error or no allowance; restore_error says why);
--       failed: the restore failed with p_error (restore_failed_at now). Analysed records only.
--
--   worker.restore_expire(p_wait_hours integer) returns integer
--       Pending restores asked more than p_wait_hours (1 to 168) ago fail as wait_expired, so the
--       transcripts they hold go on.
--
--   worker.retired_persona_counts() returns table (persona_code, persona_suggested, method, leads,
--       enrolled)
--   worker.retired_units(p_mature date) returns table (lead_id, persona_code, objection_theme,
--       approach_code, exchange_id, raised_on, sale_date, outcome, has_reply)
--       The removed leads' share of the nightly persona and approach figures, in the shape the live
--       queries give (records not under erasure, not removed, of leads not stored, or stored and still
--       waiting for their restore, pending or failed, with no live row of that figure yet: a lead
--       counts from its record or from its live rows, never both), so the figures are the same before
--       and after a removal and while the lead is back but not yet restored.
--
--   worker.restore_drop(p_lead_id text, p_apply boolean) returns jsonb
--       Gives up a failed or partial restore of a STORED lead: returns what would be given up (state,
--       reason, counts, archive time; no text) and, with p_apply, deletes its removal record and its
--       text-free exchanges; refuses ({dropped: false, reason}) for any other record or a lead not
--       stored. The manual command shows the first answer, then applies.
--
--   worker.retired_counts(p_lag boolean) returns jsonb
--       Counts for Ops and the monitor: records, analysed records, pending, pending for over 6 h,
--       pending with 2 tries or more or for over 6 h (pending_stuck), pending because a read was too
--       large for the per-query cap (pending_too_large),
--       failed, partial, failed today (IST) by reason, failed for a missing archive row; with p_lag
--       (the nightly step only) also the mirror lag: analysed leads without an archive mark, and
--       marked leads changed since their mark.
--
--   Changed from 20261222002900_lead_retention:
--     private.retention_scan  the keep reason `restore` (above); worker.retire_leads, unchanged,
--                           therefore never touches a record whose restore is pending or failed,
--                           and keeps any other record as it is (on conflict do nothing);
--     worker.clear_retired  deletes only records without analysis: an analysed record is resolved
--                           by the restore, never by the facts sync;
--     worker.prune_india_ids  an analysed record of a stored lead is never deleted: one stored again
--                           by another path becomes pending (restore_marked).
--
--   Trigger lead_retired_erased: an erasure request deletes the lead's removal record and its
--   text-free exchanges at once.
--
-- The worker functions are security definer as hub_api with an empty search path and executable
-- by hub_worker only; the private trigger function by nobody but its owner.

set role hub_api;

alter table private.lead_retired
  add column archived_at       timestamptz,
  add column analysed_at       timestamptz,
  add column content_digest    text check (content_digest ~ '^[0-9a-f]{64}$'),
  add column db_digest         text check (db_digest ~ '^[0-9a-f]{64}$'),
  add column removed           boolean,
  add column enrolled          boolean,
  add column prior_customer    boolean,
  add column sale_date         date,
  add column persona_code      text check (persona_code ~ '^(P[0-9]{2}|PROV|NCP|LOG|NMP|INSUF)$'),
  add column persona_suggested text check (persona_suggested ~ '^P[0-9]{2}$'),
  add column persona_method    text check (persona_method ~ '^[a-z0-9_]{1,64}$'),
  add column restore_state     text check (restore_state in ('pending', 'failed', 'partial')),
  add column restore_asked_at  timestamptz,
  add column restore_tries     integer not null default 0 check (restore_tries >= 0),
  add column restore_error     text check (restore_error ~ '^[a-z_]{1,40}$'),
  add column restore_failed_at timestamptz,
  add column restore_calls_missing  integer check (restore_calls_missing >= 0),
  add column restore_events_skipped integer check (restore_events_skipped >= 0),
  add constraint lead_retired_analysed_whole check (
    case when content_digest is null
         then archived_at is null and db_digest is null and removed is null and enrolled is null
              and prior_customer is null and restore_state is null and restore_tries = 0
         else archived_at is not null and db_digest is not null and removed is not null
              and enrolled is not null and prior_customer is not null end),
  add constraint lead_retired_pending_asked check (restore_state is distinct from 'pending' or restore_asked_at is not null);

create index lead_retired_restore_idx on private.lead_retired (restore_state, restore_asked_at)
  where restore_state is not null;

comment on table private.lead_retired is
  'Leads the nightly retention step removed. Without analysis: the id only, cleared when the lead is '
  'stored again with its whole call history. With analysis: the archive mark, the figures the nightly '
  'statistics need and the restore state; resolved only by the restore. Reached only through worker '
  'functions.';

create table private.retired_exchange (
  lead_id         text not null references private.lead_retired (lead_id) on delete cascade,
  exchange_id     text not null check (exchange_id ~ '^[A-Za-z0-9_.:-]{1,120}$'),
  objection_theme text not null check (objection_theme ~ '^[A-Z][A-Z0-9_]{1,31}$'),
  approach_code   text check (approach_code ~ '^[A-Z][A-Z0-9_]{1,31}$'),
  outcome         text check (outcome in ('advanced', 'pushback', 'neutral', 'unanswered')),
  has_reply       boolean not null,
  before_sale     boolean,
  raised_at       timestamptz,
  primary key (lead_id, exchange_id)
);
alter table private.retired_exchange enable row level security;
revoke all on private.retired_exchange from public, anon, authenticated, service_role;

comment on table private.retired_exchange is
  'The objection exchanges of leads removed with their analysis, without any text: what the nightly '
  'approach figures need. Deleted with the removal record.';

-- ---------------------------------------------------------------------------
-- The erasure trigger
-- ---------------------------------------------------------------------------
create function private.retired_erase()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  delete from private.lead_retired r where r.lead_id = new.lead_id;
  return null;
end
$$;

revoke all on function private.retired_erase() from public, anon, authenticated, service_role;

create trigger lead_retired_erased
  after insert on private.erasure_suppression
  for each row execute function private.retired_erase();

-- ---------------------------------------------------------------------------
-- private.retention_scan: the keep reason `restore` added (first)
-- ---------------------------------------------------------------------------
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
  restoring as (
    select r.lead_id
      from private.lead_retired r join ids on ids.lead_id = r.lead_id
     where r.restore_state in ('pending', 'failed')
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
           when rs.lead_id is not null then 'restore'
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
    left join restoring rs on rs.lead_id = l.lead_id
    left join analysed an on an.lead_id = l.lead_id
    left join private.lead_insight li on li.lead_id = l.lead_id
    cross join lateral (
      select greatest((l.last_attempt_at at time zone 'Asia/Kolkata')::date,
                      (lc.at at time zone 'Asia/Kolkata')::date,
                      l.sale_date) as last_day) d
$$;

-- ---------------------------------------------------------------------------
-- worker.retire_check
-- ---------------------------------------------------------------------------
create function worker.retire_check(p_ids text[])
returns table (lead_id text, archived_at timestamptz, content_digest text, current boolean)
language plpgsql
stable
security definer
set search_path = ''
as $$
#variable_conflict use_column
begin
  if p_ids is null or cardinality(p_ids) > 2000
     or exists (select 1 from unnest(p_ids) as u (id) where u.id is null or u.id !~ '^[A-Za-z0-9_-]{1,64}$') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_ids';
  end if;
  return query
    select l.lead_id, m.archived_at, m.content_digest,
           m.lead_id is not null and m.db_digest = private.archive_db_digest(l.lead_id)
      from (select distinct u.id from unnest(p_ids) as u (id)) ids
      join private.lead l on l.lead_id = ids.id
      left join private.lead_archive_mark m on m.lead_id = l.lead_id
     order by l.lead_id;
end
$$;

comment on function worker.retire_check(text[]) is
  'For each given stored lead: its archive mark and whether the mark is its current document (worker only).';

revoke all on function worker.retire_check(text[]) from public, anon, authenticated, service_role;
grant execute on function worker.retire_check(text[]) to hub_worker;

-- ---------------------------------------------------------------------------
-- worker.retire_analysed: the one path that deletes analysed leads
-- ---------------------------------------------------------------------------
create function worker.retire_analysed(p_ids text[], p_proofs jsonb, p_opts jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v            record;
  v_ids        text[];
  v_present    bigint;
  v_locked     text[];
  v_quiet      text[];
  v_kept       bigint;
  v_unanalysed bigint;
  v_retire     text[];
  v_unproven   bigint;
  v_changed    bigint;
  v_india      bigint;
  v_retired    bigint;
  v_got        tid[];
  v_busy       text[] := '{}';
begin
  perform pg_catalog.set_config('lock_timeout', '5s', true);
  select * into v from private.retention_opts(p_opts);
  if p_ids is null or cardinality(p_ids) > 2000
     or exists (select 1 from unnest(p_ids) as u (id) where u.id is null or u.id !~ '^[A-Za-z0-9_-]{1,64}$') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_ids';
  end if;
  if p_proofs is null or jsonb_typeof(p_proofs) is distinct from 'array' or jsonb_array_length(p_proofs) > 2000
     or exists (select 1 from jsonb_array_elements(p_proofs) as e (x)
                 where jsonb_typeof(e.x) is distinct from 'object'
                    or jsonb_typeof(e.x -> 'lead_id') is distinct from 'string'
                    or jsonb_typeof(e.x -> 'digest') is distinct from 'string'
                    or (e.x ->> 'lead_id') !~ '^[A-Za-z0-9_-]{1,64}$'
                    or (e.x ->> 'digest') !~ '^[0-9a-f]{64}$') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_proofs';
  end if;
  v_ids := array(select distinct u.id from unnest(p_ids) as u (id));

  perform pg_catalog.pg_advisory_xact_lock(18499, 31);
  if private.retention_held() then
    return jsonb_build_object('held', true, 'asked', cardinality(v_ids), 'retired', 0);
  end if;

  select count(*) into v_present from private.lead l where l.lead_id = any(v_ids);
  v_locked := array(select l.lead_id from private.lead l where l.lead_id = any(v_ids)
                     order by l.lead_id for update of l skip locked);

  -- every existing row of the document's tables and of the archive mark, locked; a lead with a row
  -- another transaction holds is left (it is being written now). After this no write can change
  -- a document before this transaction ends (see the header).
  v_got := array(select x.ctid from private.lead_insight x where x.lead_id = any(v_locked) for update skip locked);
  v_busy := v_busy || array(select x.lead_id from private.lead_insight x
                             where x.lead_id = any(v_locked) and x.ctid <> all(v_got));
  v_got := array(select x.ctid from private.lead_persona x where x.lead_id = any(v_locked) for update skip locked);
  v_busy := v_busy || array(select x.lead_id from private.lead_persona x
                             where x.lead_id = any(v_locked) and x.ctid <> all(v_got));
  v_got := array(select x.ctid from private.call x where x.lead_id = any(v_locked) for update skip locked);
  v_busy := v_busy || array(select x.lead_id from private.call x
                             where x.lead_id = any(v_locked) and x.ctid <> all(v_got));
  v_got := array(select x.ctid from private.call_analysis x where x.lead_id = any(v_locked) for update skip locked);
  v_busy := v_busy || array(select x.lead_id from private.call_analysis x
                             where x.lead_id = any(v_locked) and x.ctid <> all(v_got));
  v_got := array(select x.ctid from private.lead_item x where x.lead_id = any(v_locked) for update skip locked);
  v_busy := v_busy || array(select x.lead_id from private.lead_item x
                             where x.lead_id = any(v_locked) and x.ctid <> all(v_got));
  v_got := array(select x.ctid from private.objection_exchange x where x.lead_id = any(v_locked)
                  for update skip locked);
  v_busy := v_busy || array(select x.lead_id from private.objection_exchange x
                             where x.lead_id = any(v_locked) and x.ctid <> all(v_got));
  v_got := array(select x.ctid from private.advisor_factor x where x.lead_id = any(v_locked) for update skip locked);
  v_busy := v_busy || array(select x.lead_id from private.advisor_factor x
                             where x.lead_id = any(v_locked) and x.ctid <> all(v_got));
  v_got := array(select x.ctid from private.promise x where x.lead_id = any(v_locked) for update skip locked);
  v_busy := v_busy || array(select x.lead_id from private.promise x
                             where x.lead_id = any(v_locked) and x.ctid <> all(v_got));
  v_got := array(select x.ctid from private.promise_mark x where x.lead_id = any(v_locked) for update skip locked);
  v_busy := v_busy || array(select x.lead_id from private.promise_mark x
                             where x.lead_id = any(v_locked) and x.ctid <> all(v_got));
  v_got := array(select x.ctid from private.activity_event x
                  where x.lead_id = any(v_locked) and x.source = 'persona_hub' for update skip locked);
  v_busy := v_busy || array(select x.lead_id from private.activity_event x
                             where x.lead_id = any(v_locked) and x.source = 'persona_hub'
                               and x.ctid <> all(v_got));
  v_got := array(select x.ctid from private.lead_archive_mark x where x.lead_id = any(v_locked)
                  for update skip locked);
  v_busy := v_busy || array(select x.lead_id from private.lead_archive_mark x
                             where x.lead_id = any(v_locked) and x.ctid <> all(v_got));
  v_locked := array(select u.id from unnest(v_locked) as u (id) where u.id <> all(v_busy));

  -- the rule and every keep reason again, now, on the rows this transaction holds
  select coalesce(array_agg(s.lead_id) filter (where s.keep_reason is null and s.analysed), '{}'),
         count(*) filter (where s.keep_reason is not null),
         count(*) filter (where s.keep_reason is null and not s.analysed)
    into v_quiet, v_kept, v_unanalysed
    from private.retention_scan(v_locked, private.today_ist(), v.months, v.quiet, v.grace, v.keep_enrolled) s;

  -- the proof and the database check, both in this call: a proof entry equal to the mark's
  -- content digest, and the mark is the lead's document as it is now
  with c as materialized (
    select q.id as lead_id,
           m.lead_id is not null as marked,
           m.lead_id is not null and m.db_digest = private.archive_db_digest(q.id) as current,
           m.lead_id is not null and exists (
             select 1 from jsonb_array_elements(p_proofs) as e (x)
              where e.x ->> 'lead_id' = q.id and e.x ->> 'digest' = m.content_digest) as proven
      from unnest(v_quiet) as q (id)
      left join private.lead_archive_mark m on m.lead_id = q.id
  )
  select coalesce(array_agg(c.lead_id) filter (where c.current and c.proven), '{}'),
         count(*) filter (where not c.marked or (c.current and not c.proven)),
         count(*) filter (where c.marked and not c.current)
    into v_retire, v_unproven, v_changed
    from c;

  -- the removal record, written only for a lead whose mark is still its document (asserted again
  -- here), and never over a record whose restore is pending or failed (those leads are kept by the
  -- rule; this is the second wall)
  with w as (
    insert into private.lead_retired as r
           (lead_id, retired_at, archived_at, analysed_at, content_digest, db_digest, removed, enrolled,
            prior_customer, sale_date, persona_code, persona_suggested, persona_method,
            restore_state, restore_asked_at, restore_tries, restore_error, restore_failed_at,
            restore_calls_missing, restore_events_skipped)
    select l.lead_id, now(), m.archived_at, m.analysed_at, m.content_digest, m.db_digest,
           l.removed_at is not null, l.enrolled, l.prior_customer, l.sale_date,
           p.persona_code, p.persona_suggested, p.method, null, null, 0, null, null, null, null
      from private.lead l
      join private.lead_archive_mark m on m.lead_id = l.lead_id
      left join private.lead_persona p on p.lead_id = l.lead_id
     where l.lead_id = any(v_retire)
       and m.db_digest = private.archive_db_digest(l.lead_id)
    on conflict (lead_id) do update
       set retired_at = excluded.retired_at, archived_at = excluded.archived_at,
           analysed_at = excluded.analysed_at, content_digest = excluded.content_digest,
           db_digest = excluded.db_digest, removed = excluded.removed, enrolled = excluded.enrolled,
           prior_customer = excluded.prior_customer, sale_date = excluded.sale_date,
           persona_code = excluded.persona_code, persona_suggested = excluded.persona_suggested,
           persona_method = excluded.persona_method, restore_state = null, restore_asked_at = null,
           restore_tries = 0, restore_error = null, restore_failed_at = null,
           restore_calls_missing = null, restore_events_skipped = null
     where r.restore_state is null or r.restore_state = 'partial'
    returning r.lead_id
  )
  select coalesce(array_agg(w.lead_id), '{}') into v_retire from w;

  delete from private.retired_exchange x where x.lead_id = any(v_retire);
  insert into private.retired_exchange
         (lead_id, exchange_id, objection_theme, approach_code, outcome, has_reply, before_sale, raised_at)
  select x.lead_id, x.exchange_id, x.objection_theme, x.approach_code, x.outcome,
         x.advisor_turn is not null or x.advisor_reply_summary is not null,
         x.before_sale, coalesce(c.started_at, i.call_started_at)
    from private.objection_exchange x
    left join private.call c on c.call_id = x.call_id
    left join private.lead_item i on i.item_id = x.exchange_id
   where x.lead_id = any(v_retire);

  delete from private.india_lead_id i where i.lead_id = any(v_retire);
  get diagnostics v_india = row_count;
  -- the delete asserts once more that each lead's mark is its document at this moment
  delete from private.lead l
   where l.lead_id = any(v_retire)
     and exists (select 1 from private.lead_archive_mark m
                  where m.lead_id = l.lead_id and m.db_digest = private.archive_db_digest(l.lead_id));
  get diagnostics v_retired = row_count;
  if v_retired <> cardinality(v_retire) then
    raise exception 'document_changed' using errcode = '40001',
      detail = 'a document changed between its check and its delete; nothing of the batch is kept';
  end if;

  return jsonb_build_object(
    'held', false,
    'asked', cardinality(v_ids),
    'missing', cardinality(v_ids) - v_present,
    'locked_elsewhere', v_present - cardinality(v_locked),
    'kept', v_kept,
    'refused_unanalysed', v_unanalysed,
    'unproven', v_unproven,
    'changed', v_changed,
    'retired', v_retired,
    'india_ids_deleted', v_india);
end
$$;

comment on function worker.retire_analysed(text[], jsonb, jsonb) is
  'Deletes one batch of quiet analysed leads whose current document the warehouse provably holds '
  '(worker only): retention lock, hold flag, skip-locked rows, the rule again, then per lead the proof '
  'entry equal to the mark and the mark equal to the document now; writes the removal record and the '
  'text-free exchanges. Counts only.';

revoke all on function worker.retire_analysed(text[], jsonb, jsonb) from public, anon, authenticated, service_role;
grant execute on function worker.retire_analysed(text[], jsonb, jsonb) to hub_worker;

-- ---------------------------------------------------------------------------
-- The restore: marking, listing, holding, the record of one lead
-- ---------------------------------------------------------------------------
create function worker.restore_mark_pending(p_ids text[])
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
  update private.lead_retired r
     set restore_state = 'pending', restore_asked_at = now(), restore_tries = 0, restore_error = null,
         restore_failed_at = null
   where r.lead_id = any(p_ids)
     and r.content_digest is not null
     and r.restore_state is null
     and exists (select 1 from private.lead l where l.lead_id = r.lead_id);
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

comment on function worker.restore_mark_pending(text[]) is
  'Marks the analysed removal records of the given stored leads pending (worker only). Returns how many.';

revoke all on function worker.restore_mark_pending(text[]) from public, anon, authenticated, service_role;
grant execute on function worker.restore_mark_pending(text[]) to hub_worker;

create function worker.restore_pending_list(p_limit integer)
returns table (lead_id text, archived_at timestamptz, content_digest text, restore_tries integer,
               restore_asked_at timestamptz)
language plpgsql
stable
security definer
set search_path = ''
as $$
#variable_conflict use_column
begin
  if p_limit is null or p_limit < 1 or p_limit > 1000 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_limit';
  end if;
  return query
    select r.lead_id, r.archived_at, r.content_digest, r.restore_tries, r.restore_asked_at
      from private.lead_retired r
     where r.restore_state = 'pending'
       and exists (select 1 from private.lead l where l.lead_id = r.lead_id)
     order by r.restore_tries, r.restore_asked_at, r.lead_id
     limit p_limit;
end
$$;

comment on function worker.restore_pending_list(integer) is
  'The pending restores of stored leads, fewest tries first, then oldest asked (worker only).';

revoke all on function worker.restore_pending_list(integer) from public, anon, authenticated, service_role;
grant execute on function worker.restore_pending_list(integer) to hub_worker;

create function worker.restore_record(p_lead_id text)
returns table (lead_id text, archived_at timestamptz, content_digest text, restore_state text)
language plpgsql
stable
security definer
set search_path = ''
as $$
#variable_conflict use_column
begin
  if p_lead_id is null or p_lead_id !~ '^[A-Za-z0-9_-]{1,64}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_lead_id';
  end if;
  return query
    select r.lead_id, r.archived_at, r.content_digest, r.restore_state
      from private.lead_retired r
     where r.lead_id = p_lead_id
       and r.restore_state in ('pending', 'failed', 'partial')
       and exists (select 1 from private.lead l where l.lead_id = r.lead_id);
end
$$;

comment on function worker.restore_record(text) is
  'The removal record of one stored lead whose restore is pending, failed or partial (worker only).';

revoke all on function worker.restore_record(text) from public, anon, authenticated, service_role;
grant execute on function worker.restore_record(text) to hub_worker;

create function worker.restore_pending_among(p_ids text[])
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
  return query select r.lead_id from private.lead_retired r
                where r.lead_id = any(p_ids) and r.restore_state = 'pending';
end
$$;

comment on function worker.restore_pending_among(text[]) is
  'The given lead ids whose restore is pending: their transcripts wait (worker only).';

revoke all on function worker.restore_pending_among(text[]) from public, anon, authenticated, service_role;
grant execute on function worker.restore_pending_among(text[]) to hub_worker;

create function worker.restore_result(p_lead_id text, p_state text, p_error text)
returns boolean
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n integer;
begin
  if p_lead_id is null or p_lead_id !~ '^[A-Za-z0-9_-]{1,64}$'
     or p_state is null or p_state not in ('pending', 'failed')
     or p_error is null or p_error !~ '^[a-z_]{1,40}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_lead_id, p_state, p_error';
  end if;
  if p_state = 'pending' then
    update private.lead_retired r
       set restore_tries = r.restore_tries + 1, restore_error = p_error
     where r.lead_id = p_lead_id and r.content_digest is not null and r.restore_state = 'pending';
  else
    update private.lead_retired r
       set restore_state = 'failed', restore_error = p_error, restore_failed_at = now()
     where r.lead_id = p_lead_id and r.content_digest is not null and r.restore_state in ('pending', 'failed');
  end if;
  get diagnostics v_n = row_count;
  return v_n > 0;
end
$$;

comment on function worker.restore_result(text, text, text) is
  'Records a restore attempt that did not restore (worker only): pending counts one more try, failed '
  'ends the restore with a reason code.';

revoke all on function worker.restore_result(text, text, text) from public, anon, authenticated, service_role;
grant execute on function worker.restore_result(text, text, text) to hub_worker;

create function worker.restore_expire(p_wait_hours integer)
returns integer
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n integer;
begin
  if p_wait_hours is null or p_wait_hours < 1 or p_wait_hours > 168 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_wait_hours';
  end if;
  update private.lead_retired r
     set restore_state = 'failed', restore_error = 'wait_expired', restore_failed_at = now()
   where r.restore_state = 'pending'
     and r.restore_asked_at < now() - make_interval(hours => p_wait_hours);
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

comment on function worker.restore_expire(integer) is
  'Fails the pending restores asked more than p_wait_hours ago as wait_expired (worker only).';

revoke all on function worker.restore_expire(integer) from public, anon, authenticated, service_role;
grant execute on function worker.restore_expire(integer) to hub_worker;

-- ---------------------------------------------------------------------------
-- worker.restore_lead_analysis
-- ---------------------------------------------------------------------------
create function worker.restore_lead_analysis(p_lead_id text, p_text text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  r          record;
  v_doc      jsonb;
  v_kept     integer := 0;
  v_insight  integer := 0;
  v_persona  integer := 0;
  v_calls    integer := 0;
  v_updated  integer := 0;
  v_missing  integer := 0;
  v_items    integer := 0;
  v_exch     integer := 0;
  v_factors  integer := 0;
  v_promises integer := 0;
  v_marks    integer := 0;
  v_events   integer := 0;
  v_skipped  integer := 0;
  v_exact    boolean;
begin
  perform pg_catalog.set_config('lock_timeout', '5s', true);
  if p_lead_id is null or p_lead_id !~ '^[A-Za-z0-9_-]{1,64}$' or p_text is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_lead_id, p_text';
  end if;

  perform pg_catalog.pg_advisory_xact_lock(18499, 31);
  select x.* into r from private.lead_retired x where x.lead_id = p_lead_id for update;
  if not found or r.content_digest is null then
    return jsonb_build_object('restored', false, 'error', 'no_record');
  end if;
  if r.restore_state is null or r.restore_state not in ('pending', 'failed') then
    return jsonb_build_object('restored', false, 'error', 'not_pending');
  end if;
  -- the text is the archived document only when it hashes to the record's digest; parsed after
  if pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p_text, 'UTF8')), 'hex') <> r.content_digest then
    return jsonb_build_object('restored', false, 'error', 'digest_mismatch');
  end if;
  v_doc := p_text::jsonb;
  if jsonb_typeof(v_doc) is distinct from 'object'
     or v_doc ->> 'lead_id' is distinct from p_lead_id
     or jsonb_typeof(v_doc -> 'calls') is distinct from 'array'
     or jsonb_typeof(v_doc -> 'items') is distinct from 'array'
     or jsonb_typeof(v_doc -> 'exchanges') is distinct from 'array'
     or jsonb_typeof(v_doc -> 'factors') is distinct from 'array'
     or jsonb_typeof(v_doc -> 'promises') is distinct from 'array'
     or jsonb_typeof(v_doc -> 'persona_events') is distinct from 'array' then
    return jsonb_build_object('restored', false, 'error', 'bad_doc');
  end if;
  perform 1 from private.lead l where l.lead_id = p_lead_id for update;
  if not found then
    return jsonb_build_object('restored', false, 'error', 'lead_missing');
  end if;
  if exists (select 1 from private.erasure_suppression s where s.lead_id = p_lead_id) then
    return jsonb_build_object('restored', false, 'error', 'erased');
  end if;
  if exists (select 1 from private.lead_insight x where x.lead_id = p_lead_id)
     or exists (select 1 from private.call_analysis x where x.lead_id = p_lead_id)
     or exists (select 1 from private.lead_item x where x.lead_id = p_lead_id)
     or exists (select 1 from private.lead_persona x where x.lead_id = p_lead_id)
     or exists (select 1 from private.promise x where x.lead_id = p_lead_id)
     or exists (select 1 from private.objection_exchange x where x.lead_id = p_lead_id)
     or exists (select 1 from private.advisor_factor x where x.lead_id = p_lead_id) then
    return jsonb_build_object('restored', false, 'error', 'conflict');
  end if;

  -- the card
  if jsonb_typeof(v_doc -> 'card') = 'object' then
    insert into private.lead_insight
           (lead_id, card, placement, model, prompt_version, taxonomy_version, rules_version, source_calls,
            analysed_through, analysed_at, not_enrolled)
    values (p_lead_id, v_doc -> 'card', nullif(v_doc -> 'placement', 'null'::jsonb), v_doc ->> 'model',
            v_doc ->> 'prompt_version', v_doc ->> 'taxonomy_version', v_doc ->> 'rules_version',
            coalesce(array(select s.v from jsonb_array_elements_text(v_doc -> 'source_calls')
                                             with ordinality as s (v, n) order by s.n), '{}'),
            (v_doc ->> 'analysed_through')::timestamptz, (v_doc ->> 'analysed_at')::timestamptz,
            nullif(v_doc -> 'not_enrolled', 'null'::jsonb));
    v_insight := 1;
  end if;

  -- the persona
  if jsonb_typeof(v_doc -> 'persona') = 'object' then
    insert into private.lead_persona
           (lead_id, persona_code, persona_suggested, placement, qualified_at, method, rules_version, changed_at)
    values (p_lead_id, v_doc -> 'persona' ->> 'code', v_doc -> 'persona' ->> 'suggested',
            coalesce(nullif(v_doc -> 'persona' -> 'placement', 'null'::jsonb), '{}'::jsonb),
            (v_doc -> 'persona' ->> 'qualified_at')::timestamptz, v_doc -> 'persona' ->> 'method',
            v_doc -> 'persona' ->> 'rules_version', (v_doc -> 'persona' ->> 'changed_at')::timestamptz);
    v_persona := 1;
  end if;

  -- the latest analysis of each call that has a call row of this lead, oldest call first, so the
  -- lead_signal trigger ends on the latest call as it did when the calls were analysed
  insert into private.call_analysis
         (call_id, version, lead_id, card, persona_before, persona_after, model, prompt_version,
          rules_version, transcript_source, timings, checks, created_at)
  select c.call_id, c.version, p_lead_id, c.card, c.persona_before, c.persona_after, c.model,
         c.prompt_version, c.rules_version, c.transcript_source, c.timings, c.checks,
         c.created_at::timestamptz
    from jsonb_to_recordset(v_doc -> 'calls')
           as c (call_id text, transcript_id text, started_at text, version integer, card jsonb,
                 persona_before text, persona_after text, model text, prompt_version text,
                 rules_version text, transcript_source text, timings jsonb, checks jsonb, created_at text)
    join private.call pc on pc.call_id = c.call_id and pc.lead_id = p_lead_id
   order by pc.started_at, c.created_at::timestamptz, c.version;
  get diagnostics v_calls = row_count;
  v_missing := jsonb_array_length(v_doc -> 'calls') - v_calls;

  -- a call is marked analysed with its archived transcript only when nothing newer is there: it
  -- holds no transcript yet and is still logged or waiting for one (as the facts sync writes it),
  -- or it already holds the archived transcript. A call another transcript or state moved on is
  -- left as it is (calls_kept).
  update private.call pc
     set transcript_id = coalesce(c.transcript_id, pc.transcript_id),
         transcript_source = case when coalesce(c.transcript_id, pc.transcript_id) is not null
                                  then 'bq_transcript' else pc.transcript_source end,
         analysis_state = 'ready',
         state_changed_at = now()
    from jsonb_to_recordset(v_doc -> 'calls') as c (call_id text, transcript_id text)
   where pc.call_id = c.call_id and pc.lead_id = p_lead_id
     and ((pc.transcript_id is null and pc.analysis_state in ('logged', 'waiting_transcript'))
          or pc.transcript_id = c.transcript_id);
  get diagnostics v_updated = row_count;
  v_kept := v_calls - v_updated;

  insert into private.lead_item
         (item_id, lead_id, call_id, call_started_at, kind, category, quote, minute, is_primary, method,
          provisional, what, source, detail)
  select i.item_id, p_lead_id, i.call_id, i.call_started_at::timestamptz, i.kind, i.category, i.quote,
         i.minute, i.is_primary, i.method, i.provisional, i.what, i.source, coalesce(i.detail, '{}'::jsonb)
    from jsonb_to_recordset(v_doc -> 'items')
           as i (item_id text, call_id text, call_started_at text, kind text, category text, quote text,
                 minute numeric, is_primary boolean, method text, provisional boolean, what text,
                 source text, detail jsonb);
  get diagnostics v_items = row_count;

  insert into private.objection_exchange
         (exchange_id, lead_id, call_id, persona_code, objection_theme, lead_quote, advisor_reply_summary,
          advisor_turn, outcome, approach_code, before_sale, lead_enrolled)
  select e.exchange_id, p_lead_id, e.call_id, e.persona_code, e.objection_theme, e.lead_quote,
         e.advisor_reply_summary, e.advisor_turn, e.outcome, e.approach_code, e.before_sale, e.lead_enrolled
    from jsonb_to_recordset(v_doc -> 'exchanges')
           as e (exchange_id text, call_id text, persona_code text, objection_theme text, lead_quote text,
                 advisor_reply_summary text, advisor_turn text, outcome text, approach_code text,
                 before_sale boolean, lead_enrolled boolean);
  get diagnostics v_exch = row_count;

  insert into private.advisor_factor
         (factor_id, lead_id, call_id, call_started_at, category, what, quote, quote_speaker, minute, is_primary)
  select f.factor_id, p_lead_id, f.call_id, f.call_started_at::timestamptz, f.category, f.what, f.quote,
         f.quote_speaker, f.minute, f.is_primary
    from jsonb_to_recordset(v_doc -> 'factors')
           as f (factor_id text, call_id text, call_started_at text, category text, what text, quote text,
                 quote_speaker text, minute numeric, is_primary boolean);
  get diagnostics v_factors = row_count;

  insert into private.promise
         (lead_id, promise_key, made_by, what, quote, call_id, call_no, minute, made_on, due_on, due_source,
          resolved_by_call_id, state)
  select p_lead_id, pr.promise_key, pr.made_by, pr.what, pr.quote, pr.call_id, pr.call_no, pr.minute,
         pr.made_on::date, pr.due_on::date, pr.due_source, pr.resolved_by_call_id, pr.state
    from jsonb_to_recordset(v_doc -> 'promises')
           as pr (promise_key text, made_by text, what text, quote text, call_id text, call_no integer,
                  minute numeric, made_on text, due_on text, due_source text, resolved_by_call_id text,
                  state text);
  get diagnostics v_promises = row_count;
  -- who marked a promise is not archived, so a mark cannot be put back
  select count(*) into v_marks
    from jsonb_array_elements(v_doc -> 'promises') as pr (x)
   where jsonb_typeof(pr.x -> 'mark') = 'object';

  insert into private.activity_event (source, source_id, lead_id, occurred_at, kind, title, detail)
  select 'persona_hub', ev.source_id, p_lead_id, ev.occurred_at::timestamptz, 'persona_change', ev.title,
         coalesce(ev.detail, '{}'::jsonb)
    from jsonb_to_recordset(v_doc -> 'persona_events')
           as ev (source_id text, occurred_at text, title text, detail jsonb)
  on conflict (source, source_id) do nothing;
  get diagnostics v_events = row_count;
  v_skipped := jsonb_array_length(v_doc -> 'persona_events') - v_events;

  -- the warehouse still holds this snapshot: the lead is proven again if it goes quiet again
  insert into private.lead_archive_mark as m (lead_id, archived_at, analysed_at, content_digest, db_digest)
  values (p_lead_id, r.archived_at, r.analysed_at, r.content_digest, r.db_digest)
  on conflict (lead_id) do update
     set archived_at = excluded.archived_at, analysed_at = excluded.analysed_at,
         content_digest = excluded.content_digest, db_digest = excluded.db_digest;

  v_exact := private.archive_db_digest(p_lead_id) = r.db_digest
             and v_missing = 0 and v_skipped = 0 and v_marks = 0;
  if v_exact then
    delete from private.lead_retired x where x.lead_id = p_lead_id;
  else
    -- restored, not exactly: the record stays, with what was left out, never re-tried
    update private.lead_retired x
       set restore_state = 'partial', restore_error = null, restore_failed_at = now(),
           restore_calls_missing = v_missing, restore_events_skipped = v_skipped
     where x.lead_id = p_lead_id;
  end if;

  return jsonb_build_object(
    'restored', true,
    'exact', v_exact,
    'calls_kept', v_kept,
    'lead_insight', v_insight,
    'lead_persona', v_persona,
    'call_analysis', v_calls,
    'calls_missing', v_missing,
    'calls_updated', v_updated,
    'lead_item', v_items,
    'objection_exchange', v_exch,
    'advisor_factor', v_factors,
    'promise', v_promises,
    'marks_dropped', v_marks,
    'persona_events', v_events,
    'events_skipped', v_skipped);
end
$$;

comment on function worker.restore_lead_analysis(text, text) is
  'Puts one returning lead''s archived analysis back atomically from the canonical document text '
  '(worker only); refuses, writing nothing, unless the text hashes to its pending or failed analysed '
  'removal record''s digest, the lead is stored, not erased and has no analysis row. Returns counts '
  'per table and whether it is exact; a restore that is not exact keeps the record as partial.';

revoke all on function worker.restore_lead_analysis(text, text) from public, anon, authenticated, service_role;
grant execute on function worker.restore_lead_analysis(text, text) to hub_worker;

-- ---------------------------------------------------------------------------
-- The removed leads' share of the nightly figures, and the counts for Ops
-- ---------------------------------------------------------------------------
create function worker.retired_persona_counts()
returns table (persona_code text, persona_suggested text, method text, leads bigint, enrolled bigint)
language plpgsql
stable
security definer
set search_path = ''
as $$
#variable_conflict use_column
begin
  return query
    select r.persona_code, r.persona_suggested, coalesce(r.persona_method, 'unknown'),
           count(*), count(*) filter (where r.enrolled and not r.prior_customer)
      from private.lead_retired r
     where r.content_digest is not null
       and not r.removed
       and r.persona_code is not null
       and not exists (select 1 from private.erasure_suppression e where e.lead_id = r.lead_id)
       and (not exists (select 1 from private.lead l where l.lead_id = r.lead_id)
            or (r.restore_state in ('pending', 'failed')
                and not exists (select 1 from private.lead_persona p where p.lead_id = r.lead_id)))
     group by 1, 2, 3;
end
$$;

comment on function worker.retired_persona_counts() is
  'Leads removed with their analysis, grouped as the nightly persona figures group live leads (worker only).';

revoke all on function worker.retired_persona_counts() from public, anon, authenticated, service_role;
grant execute on function worker.retired_persona_counts() to hub_worker;

create function worker.retired_units(p_mature date)
returns table (lead_id text, persona_code text, objection_theme text, approach_code text, exchange_id text,
               raised_on date, sale_date date, outcome text, has_reply boolean)
language plpgsql
stable
security definer
set search_path = ''
as $$
#variable_conflict use_column
begin
  if p_mature is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_mature';
  end if;
  return query
    with first_raise as (
      select distinct on (x.lead_id, x.objection_theme) x.*,
             (x.raised_at at time zone 'Asia/Kolkata')::date as raised_on
        from private.retired_exchange x
       where x.before_sale is distinct from false
         and x.raised_at is not null
       order by x.lead_id, x.objection_theme, x.raised_at, x.exchange_id
    )
    select f.lead_id, r.persona_code, f.objection_theme, f.approach_code, f.exchange_id, f.raised_on,
           r.sale_date, f.outcome, f.has_reply
      from first_raise f
      join private.lead_retired r on r.lead_id = f.lead_id
      join app.persona p on p.pid = r.persona_code
     where not r.removed
       and not exists (select 1 from private.erasure_suppression e where e.lead_id = f.lead_id)
       and (not exists (select 1 from private.lead l where l.lead_id = f.lead_id)
            or (r.restore_state in ('pending', 'failed')
                and not exists (select 1 from private.objection_exchange o where o.lead_id = f.lead_id)))
       and f.approach_code is not null
       and (r.sale_date is null or f.raised_on <= r.sale_date)
       and f.raised_on <= p_mature;
end
$$;

comment on function worker.retired_units(date) is
  'The approach units of leads removed with their analysis, in the shape the live query gives (worker only).';

revoke all on function worker.retired_units(date) from public, anon, authenticated, service_role;
grant execute on function worker.retired_units(date) to hub_worker;

create function worker.retired_counts(p_lag boolean)
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v_today_start timestamptz := (private.today_ist()::timestamp at time zone 'Asia/Kolkata');
  v_lag         jsonb := null;
begin
  if p_lag is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_lag';
  end if;
  if p_lag then
    with analysed as (
                select x.lead_id from private.lead_insight x
      union     select x.lead_id from private.call_analysis x
      union     select x.lead_id from private.lead_item x
      union     select x.lead_id from private.lead_persona x
      union     select x.lead_id from private.promise x
      union     select x.lead_id from private.objection_exchange x
      union     select x.lead_id from private.advisor_factor x
    ),
    ca as (select x.lead_id, max(x.created_at) as at from private.call_analysis x group by x.lead_id),
    pm as (select x.lead_id, max(x.marked_at) as at from private.promise_mark x group by x.lead_id)
    select jsonb_build_object(
             'unmarked', count(*) filter (where m.lead_id is null),
             'behind', count(*) filter (where m.lead_id is not null
                                          and greatest(li.analysed_at, lp.changed_at, ca.at, pm.at) > m.archived_at))
      into v_lag
      from analysed a
      left join private.lead_archive_mark m on m.lead_id = a.lead_id
      left join private.lead_insight li on li.lead_id = a.lead_id
      left join private.lead_persona lp on lp.lead_id = a.lead_id
      left join ca on ca.lead_id = a.lead_id
      left join pm on pm.lead_id = a.lead_id
     where not exists (select 1 from private.erasure_suppression s where s.lead_id = a.lead_id);
  end if;
  return jsonb_build_object(
    'mirror_lag', v_lag,
    'records', (select count(*) from private.lead_retired),
    'analysed', (select count(*) from private.lead_retired r where r.content_digest is not null),
    'pending', (select count(*) from private.lead_retired r where r.restore_state = 'pending'),
    'pending_over_6h', (select count(*) from private.lead_retired r
                         where r.restore_state = 'pending' and r.restore_asked_at < now() - interval '6 hours'),
    'pending_stuck', (select count(*) from private.lead_retired r
                       where r.restore_state = 'pending'
                         and (r.restore_tries >= 2 or r.restore_asked_at < now() - interval '6 hours'
                              or r.restore_error in ('archive_row_missing', 'schema_unknown', 'rejected'))),
    'pending_too_large', (select count(*) from private.lead_retired r
                           where r.restore_state = 'pending' and r.restore_error = 'read_too_large'),
    'failed', (select count(*) from private.lead_retired r where r.restore_state = 'failed'),
    'partial', (select count(*) from private.lead_retired r where r.restore_state = 'partial'),
    'failed_today', (select coalesce(jsonb_object_agg(f.restore_error, f.n), '{}'::jsonb)
                       from (select r.restore_error, count(*) as n from private.lead_retired r
                              where r.restore_state = 'failed' and r.restore_failed_at >= v_today_start
                              group by r.restore_error) f),
    'row_missing', (select count(*) from private.lead_retired r
                     where r.restore_state in ('pending', 'failed') and r.restore_error = 'archive_row_missing'));
end
$$;

comment on function worker.retired_counts(boolean) is
  'Counts of removal records and restores for Ops and the monitor, with p_lag also the mirror lag '
  '(worker only); no lead id.';

revoke all on function worker.retired_counts(boolean) from public, anon, authenticated, service_role;
grant execute on function worker.retired_counts(boolean) to hub_worker;

-- ---------------------------------------------------------------------------
-- worker.restore_drop: giving up a failed or partial restore (the manual command)
-- ---------------------------------------------------------------------------
create function worker.restore_drop(p_lead_id text, p_apply boolean)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  r           record;
  v_exchanges integer;
begin
  if p_lead_id is null or p_lead_id !~ '^[A-Za-z0-9_-]{1,64}$' or p_apply is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_lead_id, p_apply';
  end if;
  perform pg_catalog.pg_advisory_xact_lock(18499, 31);
  select x.* into r from private.lead_retired x where x.lead_id = p_lead_id for update;
  if not found or r.content_digest is null then
    return jsonb_build_object('dropped', false, 'reason', 'no_record');
  end if;
  if r.restore_state is null or r.restore_state not in ('failed', 'partial') then
    return jsonb_build_object('dropped', false, 'reason', 'not_failed_or_partial');
  end if;
  if not exists (select 1 from private.lead l where l.lead_id = p_lead_id) then
    return jsonb_build_object('dropped', false, 'reason', 'lead_not_stored');
  end if;
  select count(*) into v_exchanges from private.retired_exchange x where x.lead_id = p_lead_id;
  if p_apply then
    delete from private.lead_retired x where x.lead_id = p_lead_id;
  end if;
  return jsonb_build_object(
    'dropped', p_apply,
    'droppable', true,
    'state', r.restore_state,
    'reason', r.restore_error,
    'tries', r.restore_tries,
    'calls_missing', r.restore_calls_missing,
    'events_skipped', r.restore_events_skipped,
    'exchanges', v_exchanges,
    'archived_at', r.archived_at);
end
$$;

comment on function worker.restore_drop(text, boolean) is
  'Gives up the failed or partial restore of a stored lead (worker only): with p_apply false only '
  'says what would be given up; with true deletes its removal record and text-free exchanges. Counts '
  'only.';

revoke all on function worker.restore_drop(text, boolean) from public, anon, authenticated, service_role;
grant execute on function worker.restore_drop(text, boolean) to hub_worker;

-- ---------------------------------------------------------------------------
-- Changed from 20261222002900_lead_retention
-- ---------------------------------------------------------------------------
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
  -- an analysed record is resolved by the restore, never here
  delete from private.lead_retired r where r.lead_id = any(p_ids) and r.content_digest is null;
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

comment on function worker.clear_retired(text[]) is
  'Deletes the removal records without analysis of the given lead ids (at most 10000), once the facts '
  'sync stored them again with their whole call history (worker only). Returns how many.';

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
  v_marked  bigint;
begin
  perform pg_catalog.set_config('lock_timeout', '5s', true);
  perform pg_catalog.pg_advisory_xact_lock(18499, 31);
  if private.retention_held() then
    return jsonb_build_object('held', true, 'deleted', 0, 'retired_erased', 0, 'retired_stored', 0,
                              'restore_marked', 0);
  end if;
  delete from private.india_lead_id i
   where not exists (select 1 from private.lead l where l.lead_id = i.lead_id);
  get diagnostics v_deleted = row_count;
  delete from private.lead_retired r
   where exists (select 1 from private.erasure_suppression s where s.lead_id = r.lead_id);
  get diagnostics v_erased = row_count;
  -- a lead stored again by a path that does not clear its record (the backfill loader, say)
  delete from private.lead_retired r
   where r.content_digest is null
     and exists (select 1 from private.lead l where l.lead_id = r.lead_id);
  get diagnostics v_stored = row_count;
  -- such a lead with an analysed record is not cleared: its restore is asked for
  update private.lead_retired r
     set restore_state = 'pending', restore_asked_at = now(), restore_tries = 0, restore_error = null,
         restore_failed_at = null
   where r.content_digest is not null
     and r.restore_state is null
     and exists (select 1 from private.lead l where l.lead_id = r.lead_id);
  get diagnostics v_marked = row_count;
  return jsonb_build_object('held', false, 'deleted', v_deleted, 'retired_erased', v_erased,
                            'retired_stored', v_stored, 'restore_marked', v_marked);
end
$$;

reset role;
