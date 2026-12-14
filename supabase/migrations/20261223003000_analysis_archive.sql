-- The nightly mirror of finished analysis to a warehouse table: what the worker reads to build
-- one document per analysed lead, and where it records what the warehouse already holds.
--
--   private.lead_archive_mark (lead_id, archived_at, analysed_at, content_digest, db_digest)
--       One row per lead whose current analysis the warehouse holds: when the load job that
--       carried it was built (archived_at, also the warehouse partition key), the card's
--       analysed_at at that time and the SHA-256 of the canonical document text
--       (content_digest), and db_digest: the SHA-256 of the same document as jsonb text, which the
--       database can recompute itself (private.archive_db_digest), so an unchanged lead is found
--       without sending its document anywhere; db_digest never leaves the database. Cascades with
--       the lead. RLS on, no policy, no grant: only the functions below
--       reach it.
--
--   private.archive_doc(p_lead_id text) returns jsonb
--       The one builder of a lead's document (below), used by worker.archive_docs and by
--       private.archive_db_digest(p_lead_id) (hex SHA-256 of convert_to(doc::text, 'UTF8')).
--
--   private.archive_time(p timestamptz) returns text
--       A time as fixed text, UTC, microseconds, 'YYYY-MM-DDTHH:MI:SS.ffffffZ', whatever the
--       session's time zone: the document's bytes (and so its digest) never depend on a setting.
--
--   worker.archive_changed(p_after timestamptz, p_after_lead text, p_limit integer)
--       returns table (lead_id text, changed_at timestamptz, archived_digest text, stale boolean)
--       The analysed leads (a row in lead_insight, call_analysis, lead_item, lead_persona,
--       promise, objection_exchange or advisor_factor) that are not under erasure, in
--       (changed_at, lead_id) order after the given position (p_after null: from the start), at
--       most p_limit (1 to 5000). changed_at is the latest of lead_insight.analysed_at,
--       lead_persona.changed_at, the newest call_analysis.created_at and the newest
--       promise_mark.marked_at, and 2000-01-01 UTC for a lead with none of those (items or
--       exchanges only). archived_digest is the lead's mark (null: never archived). The position
--       is a pair so that any number of leads sharing one changed_at (a bulk import writes many
--       in one transaction) are paged through without being skipped or read for ever. stale: the
--       listed lead's database digest differs from its mark's, or it has none (only those are
--       downloaded).
--
--   worker.archive_docs(p_ids text[]) returns table (lead_id text, doc jsonb)
--       private.archive_doc of each given lead (at most 5000 ids) that is stored and not under erasure:
--       schema_version 1, lead_id, the card and its columns (analysed_at, analysed_through,
--       model, prompt_version, taxonomy_version, rules_version, source_calls, card, placement,
--       not_enrolled; null when the lead has no card), persona (null when none), and six arrays
--       in a fixed order: calls (the latest call_analysis version of each call, with the call's
--       transcript id and start time when the call row exists) by call_id, items by item_id,
--       exchanges by exchange_id, factors by factor_id, promises (each with its mark's value
--       and time, or null; never who marked it) by promise_key, and persona_events (the persona
--       changes the analysis itself wrote to activity_event, source persona_hub, kind
--       persona_change) by occurred_at then source_id. Times are private.archive_time text,
--       dates 'YYYY-MM-DD'; jsonb columns are carried as they are. The worker turns the document
--       into canonical text (sorted keys, compact separators, decimals as written) and hashes
--       those bytes; nothing else is held: no name, phone, email, user id, transcript or lead
--       fact beyond the id (of a call: its start time and transcript id only).
--
--   worker.mark_archived(p_rows jsonb) returns integer
--       Upserts the marks of a chunk the warehouse accepted: an array (at most 5000) of
--       {lead_id, archived_at, analysed_at, digest, db_digest}. A lead no longer stored is left out. Returns
--       how many marks were written.
--
--   worker.archive_sweep(p_slices integer, p_slice integer, p_after_lead text, p_limit integer)
--       returns jsonb {checked, last_lead, stale: [{lead_id, marked}]}
--       One slice of ALL analysed leads not under erasure, for the nightly full check that
--       catches what the changed_at order cannot see (a writer that moves no stamp, a lead first
--       written with an older stamp, items-only leads, deleted rows): the leads whose stable hash
--       (the first 28 bits of md5(lead_id)) modulo p_slices (1 to 31) is p_slice, in lead_id
--       order after p_after_lead, at most p_limit (1 to 5000), each compared in the database with
--       its mark; only the leads that differ (or have no mark) are returned, with how many were
--       checked and the last id checked (where the next call resumes). The worker picks the slice
--       from the IST day number, so every lead is checked once every p_slices days.
--
-- The erased ids the mirror appends to the warehouse come from worker.erasure_suppression (a
-- view the worker already reads). The four worker functions are security definer as hub_api
-- with an empty search path and executable by hub_worker only; the private functions by nobody
-- but their owner.

set role hub_api;

create table private.lead_archive_mark (
  lead_id        text primary key references private.lead (lead_id) on delete cascade,
  archived_at    timestamptz not null,
  analysed_at    timestamptz,
  content_digest text not null check (content_digest ~ '^[0-9a-f]{64}$'),
  db_digest      text not null check (db_digest ~ '^[0-9a-f]{64}$')
);
alter table private.lead_archive_mark enable row level security;
revoke all on private.lead_archive_mark from public, anon, authenticated, service_role;

comment on table private.lead_archive_mark is
  'What the warehouse archive holds for each lead: the load time, the card''s analysed_at and the '
  'SHA-256 of the canonical document text. Reached only through worker.archive_changed and '
  'worker.mark_archived.';

-- ---------------------------------------------------------------------------
-- Fixed time text
-- ---------------------------------------------------------------------------
create function private.archive_time(p timestamptz)
returns text
language sql
stable
set search_path = ''
as $$
  select pg_catalog.to_char(p at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')
$$;

comment on function private.archive_time(timestamptz) is
  'A time as UTC text with microseconds and a Z, independent of the session time zone.';

revoke all on function private.archive_time(timestamptz) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- The document, built in one place, and its database digest
-- ---------------------------------------------------------------------------
create function private.archive_doc(p_lead_id text)
returns jsonb
language sql
stable
set search_path = ''
as $$
  select
     jsonb_build_object(
       'schema_version', 1,
       'lead_id', l.lead_id,
       'analysed_at', private.archive_time(li.analysed_at),
       'analysed_through', private.archive_time(li.analysed_through),
       'model', li.model,
       'prompt_version', li.prompt_version,
       'taxonomy_version', li.taxonomy_version,
       'rules_version', li.rules_version,
       'source_calls', to_jsonb(li.source_calls),
       'card', li.card,
       'placement', li.placement,
       'not_enrolled', li.not_enrolled,
       'persona', (
         select jsonb_build_object(
                  'code', p.persona_code,
                  'suggested', p.persona_suggested,
                  'placement', p.placement,
                  'qualified_at', private.archive_time(p.qualified_at),
                  'method', p.method,
                  'rules_version', p.rules_version,
                  'changed_at', private.archive_time(p.changed_at))
           from private.lead_persona p where p.lead_id = l.lead_id),
       'calls', coalesce((
         select jsonb_agg(jsonb_build_object(
                  'call_id', ca.call_id,
                  'transcript_id', c.transcript_id,
                  'started_at', private.archive_time(c.started_at),
                  'version', ca.version,
                  'card', ca.card,
                  'persona_before', ca.persona_before,
                  'persona_after', ca.persona_after,
                  'model', ca.model,
                  'prompt_version', ca.prompt_version,
                  'rules_version', ca.rules_version,
                  'transcript_source', ca.transcript_source,
                  'timings', ca.timings,
                  'checks', ca.checks,
                  'created_at', private.archive_time(ca.created_at))
                order by ca.call_id)
           from (select distinct on (x.call_id) x.*
                   from private.call_analysis x
                  where x.lead_id = l.lead_id
                  order by x.call_id, x.version desc) ca
           left join private.call c on c.call_id = ca.call_id), '[]'::jsonb),
       'items', coalesce((
         select jsonb_agg(jsonb_build_object(
                  'item_id', i.item_id,
                  'call_id', i.call_id,
                  'call_started_at', private.archive_time(i.call_started_at),
                  'kind', i.kind,
                  'category', i.category,
                  'quote', i.quote,
                  'minute', i.minute,
                  'is_primary', i.is_primary,
                  'method', i.method,
                  'provisional', i.provisional,
                  'what', i.what,
                  'source', i.source,
                  'detail', i.detail)
                order by i.item_id)
           from private.lead_item i where i.lead_id = l.lead_id), '[]'::jsonb),
       'exchanges', coalesce((
         select jsonb_agg(jsonb_build_object(
                  'exchange_id', e.exchange_id,
                  'call_id', e.call_id,
                  'persona_code', e.persona_code,
                  'objection_theme', e.objection_theme,
                  'lead_quote', e.lead_quote,
                  'advisor_reply_summary', e.advisor_reply_summary,
                  'advisor_turn', e.advisor_turn,
                  'outcome', e.outcome,
                  'approach_code', e.approach_code,
                  'before_sale', e.before_sale,
                  'lead_enrolled', e.lead_enrolled)
                order by e.exchange_id)
           from private.objection_exchange e where e.lead_id = l.lead_id), '[]'::jsonb),
       'factors', coalesce((
         select jsonb_agg(jsonb_build_object(
                  'factor_id', f.factor_id,
                  'call_id', f.call_id,
                  'call_started_at', private.archive_time(f.call_started_at),
                  'category', f.category,
                  'what', f.what,
                  'quote', f.quote,
                  'quote_speaker', f.quote_speaker,
                  'minute', f.minute,
                  'is_primary', f.is_primary)
                order by f.factor_id)
           from private.advisor_factor f where f.lead_id = l.lead_id), '[]'::jsonb),
       'promises', coalesce((
         select jsonb_agg(jsonb_build_object(
                  'promise_key', pr.promise_key,
                  'made_by', pr.made_by,
                  'what', pr.what,
                  'quote', pr.quote,
                  'call_id', pr.call_id,
                  'call_no', pr.call_no,
                  'minute', pr.minute,
                  'made_on', pg_catalog.to_char(pr.made_on, 'YYYY-MM-DD'),
                  'due_on', pg_catalog.to_char(pr.due_on, 'YYYY-MM-DD'),
                  'due_source', pr.due_source,
                  'resolved_by_call_id', pr.resolved_by_call_id,
                  'state', pr.state,
                  'mark', case when pk.lead_id is null then null else jsonb_build_object(
                            'mark', pk.mark,
                            'marked_at', private.archive_time(pk.marked_at)) end)
                order by pr.promise_key)
           from private.promise pr
           left join private.promise_mark pk
             on pk.lead_id = pr.lead_id and pk.promise_key = pr.promise_key
          where pr.lead_id = l.lead_id), '[]'::jsonb),
       'persona_events', coalesce((
         select jsonb_agg(jsonb_build_object(
                  'source_id', ev.source_id,
                  'occurred_at', private.archive_time(ev.occurred_at),
                  'title', ev.title,
                  'detail', ev.detail)
                order by ev.occurred_at, ev.source_id)
           from private.activity_event ev
          where ev.lead_id = l.lead_id and ev.source = 'persona_hub'
            and ev.kind = 'persona_change'), '[]'::jsonb))
    from private.lead l
    left join private.lead_insight li on li.lead_id = l.lead_id
   where l.lead_id = p_lead_id
$$;

comment on function private.archive_doc(text) is
  'The archive document of one stored lead (null when the lead is not stored): the one builder '
  'behind worker.archive_docs and the database digest.';

revoke all on function private.archive_doc(text) from public, anon, authenticated, service_role;

create function private.archive_db_digest(p_lead_id text)
returns text
language sql
stable
set search_path = ''
as $$
  select pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(private.archive_doc(p_lead_id)::text, 'UTF8')), 'hex')
$$;

comment on function private.archive_db_digest(text) is
  'SHA-256 (hex) of the lead''s archive document as jsonb text: compared with the mark so an '
  'unchanged lead is never downloaded. Never leaves the database.';

revoke all on function private.archive_db_digest(text) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- worker.archive_changed
-- ---------------------------------------------------------------------------
create function worker.archive_changed(p_after timestamptz, p_after_lead text, p_limit integer)
returns table (lead_id text, changed_at timestamptz, archived_digest text, stale boolean)
language plpgsql
stable
security definer
set search_path = ''
as $$
#variable_conflict use_column
begin
  if p_limit is null or p_limit < 1 or p_limit > 5000
     or (p_after_lead is not null and p_after_lead !~ '^[A-Za-z0-9_-]{0,64}$') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_after_lead, p_limit';
  end if;
  return query
    with ca as (
      select x.lead_id, max(x.created_at) as at from private.call_analysis x group by x.lead_id
    ),
    pm as (
      select x.lead_id, max(x.marked_at) as at from private.promise_mark x group by x.lead_id
    ),
    analysed as (
                select x.lead_id from private.lead_insight x
      union     select x.lead_id from private.call_analysis x
      union     select x.lead_id from private.lead_item x
      union     select x.lead_id from private.lead_persona x
      union     select x.lead_id from private.promise x
      union     select x.lead_id from private.objection_exchange x
      union     select x.lead_id from private.advisor_factor x
    ),
    changed as (
      select l.lead_id,
             greatest(li.analysed_at, lp.changed_at, ca.at, pm.at,
                      timestamptz '2000-01-01 00:00:00+00') as changed_at
        from analysed a
        join private.lead l on l.lead_id = a.lead_id
        left join private.lead_insight li on li.lead_id = l.lead_id
        left join private.lead_persona lp on lp.lead_id = l.lead_id
        left join ca on ca.lead_id = l.lead_id
        left join pm on pm.lead_id = l.lead_id
       where not exists (select 1 from private.erasure_suppression s where s.lead_id = l.lead_id)
    )
    select g.lead_id, g.changed_at, g.content_digest,
           g.db_digest is null or g.db_digest is distinct from private.archive_db_digest(g.lead_id)
      from (select c.lead_id, c.changed_at, m.content_digest, m.db_digest
              from changed c
              left join private.lead_archive_mark m on m.lead_id = c.lead_id
             where p_after is null or (c.changed_at, c.lead_id) > (p_after, coalesce(p_after_lead, ''))
             order by c.changed_at, c.lead_id
             limit p_limit) g
     order by g.changed_at, g.lead_id;
end
$$;

comment on function worker.archive_changed(timestamptz, text, integer) is
  'Analysed leads not under erasure, in (changed_at, lead_id) order after the given position, '
  'with the digest the warehouse holds for each (worker only).';

revoke all on function worker.archive_changed(timestamptz, text, integer)
  from public, anon, authenticated, service_role;
grant execute on function worker.archive_changed(timestamptz, text, integer) to hub_worker;

-- ---------------------------------------------------------------------------
-- worker.archive_docs
-- ---------------------------------------------------------------------------
create function worker.archive_docs(p_ids text[])
returns table (lead_id text, doc jsonb)
language plpgsql
stable
security definer
set search_path = ''
as $$
#variable_conflict use_column
begin
  if p_ids is null or cardinality(p_ids) > 5000
     or exists (select 1 from unnest(p_ids) as u (id) where u.id is null or u.id !~ '^[A-Za-z0-9_-]{1,64}$') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_ids';
  end if;
  return query
    with ids as (select distinct u.id as lead_id from unnest(p_ids) as u (id))
    select l.lead_id, private.archive_doc(l.lead_id)
      from ids
      join private.lead l on l.lead_id = ids.lead_id
     where not exists (select 1 from private.erasure_suppression s where s.lead_id = l.lead_id);
end
$$;

comment on function worker.archive_docs(text[]) is
  'One analysis document per given stored lead not under erasure (worker only): the card, the '
  'persona, the latest analysis of each call, items, exchanges, advisor factors, promises with '
  'their marks (value and time) and the persona changes, arrays in key order, times as fixed UTC text.';

revoke all on function worker.archive_docs(text[]) from public, anon, authenticated, service_role;
grant execute on function worker.archive_docs(text[]) to hub_worker;

-- ---------------------------------------------------------------------------
-- worker.archive_sweep
-- ---------------------------------------------------------------------------
create function worker.archive_sweep(p_slices integer, p_slice integer, p_after_lead text, p_limit integer)
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v_out jsonb;
begin
  if p_slices is null or p_slices < 1 or p_slices > 31
     or p_slice is null or p_slice < 0 or p_slice >= p_slices
     or p_limit is null or p_limit < 1 or p_limit > 5000
     or (p_after_lead is not null and p_after_lead !~ '^[A-Za-z0-9_-]{0,64}$') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_slices, p_slice, p_after_lead, p_limit';
  end if;
  with analysed as (
              select x.lead_id from private.lead_insight x
    union     select x.lead_id from private.call_analysis x
    union     select x.lead_id from private.lead_item x
    union     select x.lead_id from private.lead_persona x
    union     select x.lead_id from private.promise x
    union     select x.lead_id from private.objection_exchange x
    union     select x.lead_id from private.advisor_factor x
  ),
  page as (
    select a.lead_id, m.db_digest, m.lead_id is not null as marked
      from analysed a
      left join private.lead_archive_mark m on m.lead_id = a.lead_id
     where (('x' || substr(md5(a.lead_id), 1, 7))::bit(28)::integer % p_slices) = p_slice
       and a.lead_id > coalesce(p_after_lead, '')
       and not exists (select 1 from private.erasure_suppression s where s.lead_id = a.lead_id)
     order by a.lead_id
     limit p_limit
  ),
  checked as (
    select p.lead_id, p.marked,
           p.db_digest is null or p.db_digest is distinct from private.archive_db_digest(p.lead_id) as stale
      from page p
  )
  select jsonb_build_object(
           'checked', (select count(*) from checked),
           'last_lead', (select max(c.lead_id) from checked c),
           'stale', coalesce((select jsonb_agg(jsonb_build_object('lead_id', c.lead_id, 'marked', c.marked)
                                               order by c.lead_id)
                                from checked c where c.stale), '[]'::jsonb))
    into v_out;
  return v_out;
end
$$;

comment on function worker.archive_sweep(integer, integer, text, integer) is
  'Checks in the database the next p_limit leads after p_after_lead of one slice (stable hash of the '
  'lead id modulo p_slices) of all analysed leads not under erasure; returns {checked, last_lead, '
  'stale: [{lead_id, marked}]}: only the leads whose document differs from the mark (worker only).';

revoke all on function worker.archive_sweep(integer, integer, text, integer)
  from public, anon, authenticated, service_role;
grant execute on function worker.archive_sweep(integer, integer, text, integer) to hub_worker;

-- ---------------------------------------------------------------------------
-- worker.mark_archived
-- ---------------------------------------------------------------------------
create function worker.mark_archived(p_rows jsonb)
returns integer
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n integer;
begin
  if p_rows is null or jsonb_typeof(p_rows) is distinct from 'array' or jsonb_array_length(p_rows) > 5000
     or exists (select 1 from jsonb_array_elements(p_rows) as e (v) where jsonb_typeof(e.v) is distinct from 'object') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_rows';
  end if;
  if exists (
    select 1
      from jsonb_to_recordset(p_rows)
             as r (lead_id text, archived_at timestamptz, analysed_at timestamptz, digest text, db_digest text)
     where r.lead_id is null or r.lead_id !~ '^[A-Za-z0-9_-]{1,64}$'
        or r.archived_at is null
        or r.digest is null or r.digest !~ '^[0-9a-f]{64}$'
        or r.db_digest is null or r.db_digest !~ '^[0-9a-f]{64}$') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_rows';
  end if;
  insert into private.lead_archive_mark as m (lead_id, archived_at, analysed_at, content_digest, db_digest)
  select distinct on (r.lead_id) r.lead_id, r.archived_at, r.analysed_at, r.digest, r.db_digest
    from jsonb_to_recordset(p_rows)
           as r (lead_id text, archived_at timestamptz, analysed_at timestamptz, digest text, db_digest text)
    join private.lead l on l.lead_id = r.lead_id
   order by r.lead_id, r.archived_at desc
  on conflict (lead_id) do update
     set archived_at = excluded.archived_at,
         analysed_at = excluded.analysed_at,
         content_digest = excluded.content_digest,
         db_digest = excluded.db_digest;
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

comment on function worker.mark_archived(jsonb) is
  'Records what the warehouse accepted for a chunk of leads (worker only): [{lead_id, archived_at, '
  'analysed_at, digest, db_digest}], at most 5000; leads no longer stored are left out. Returns how many.';

revoke all on function worker.mark_archived(jsonb) from public, anon, authenticated, service_role;
grant execute on function worker.mark_archived(jsonb) to hub_worker;

reset role;
