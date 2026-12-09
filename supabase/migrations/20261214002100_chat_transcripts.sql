-- Lead chat reads the call transcripts: a store of masked call transcripts per lead, filled by a
-- hand-off from the call analysis and by at most one BigQuery fill per lead per IST day on the
-- first question about it; answers then read only the passages of the request's own lead.
--
-- Masked text only: the worker masks every transcript before it reaches these functions, and the
-- database refuses any body that its own structured-data patterns (private.chat_mask_basic) would
-- change. No browser function returns stored text; the API roles reach none of the new objects.
--
-- Tables (RLS on, no policies, no grant to any role, like every private table):
--   private.chat_tx_lead     one row per lead the store knows: stored size, last question, fill lease,
--                            the IST day of the last BigQuery fill claim (one a day) and the back-off
--   private.chat_tx_call     one row per stored call: the whole masked call in compact form
--                            (compressed by TOAST), passage offsets, the size counted in SQL
--   private.chat_tx_miss     calls that cannot be stored now, and until when that holds
--   private.chat_group_cache the group figures of worker.chat_group, per lead per IST day
--   private.chat_group_cache_reset  one row: when the cache was last cleared because a lead was
--                            erased, removed or deleted (a cached row computed before it is never served)
-- All four cascade with the lead (and the call). The store is not in worker.export_rows.
-- The group cache holds other leads' advisor reply summaries, so it is cleared whole whenever any
-- lead is erased (a row in private.erasure_suppression), marked removed or deleted (triggers on
-- those tables, private.chat_group_cache_clear).
--
-- Worker functions (security definer as hub_api, search_path '', execute for hub_worker only).
-- Functions keyed by a request are fenced on state 'running', the caller's worker id and a live
-- request lease, and re-check the asker's access at that moment (private.chat_recheck, the rules
-- of worker.chat_context), refusing the request with scope_lost or role:
--   worker.chat_tx_plan(p_request_id bigint, p_worker_id text, p_opts jsonb)
--   worker.chat_tx_put(p_request_id bigint, p_worker_id text, p_fill_token uuid, p_calls jsonb)
--   worker.chat_tx_fill_done(p_request_id bigint, p_worker_id text, p_fill_token uuid, p_result jsonb)
--   worker.chat_transcript(p_request_id bigint, p_worker_id text, p_opts jsonb)
--   worker.chat_tx_handoff_want(p_keys jsonb)
--   worker.chat_tx_handoff_put(p_calls jsonb)
--   worker.prune_chat_tx(p_masker text)
--   worker.chat_tx_stats()
--
-- Private helpers (revoked from every role): chat_tx_conf, chat_tx_int, chat_recheck,
-- chat_tx_db_bytes, chat_tx_evict, chat_tx_make_room, chat_tx_check_call, chat_tx_sync_lead,
-- chat_tx_store_call, chat_tx_note_miss.
--
-- Changes to existing objects: two progress steps (fetching, transcripts) in chat_request's check
-- and worker.chat_heartbeat; five ledger columns in chat_usage and one in chat_user_day; the flag
-- chat_transcripts (use, handoff and fill all false); private.chat_status gains the key
-- transcripts; worker.chat_group reads and writes private.chat_group_cache; worker.prune_chat also
-- deletes cache rows older than two days. With the flag as deployed, nothing an older worker or
-- web app does behaves differently.

set role hub_api;

-- ---------------------------------------------------------------------------
-- Tables
-- ---------------------------------------------------------------------------

create table private.chat_tx_lead (
  lead_id         text primary key references private.lead (lead_id) on delete cascade,
  first_stored_at timestamptz,
  -- start of the newest stored call (retention of leads nobody asked about)
  newest_call_at  timestamptz,
  -- the last question that read this lead's transcripts; null: never asked
  last_used_at    timestamptz,
  calls_stored    integer not null default 0 check (calls_stored >= 0),
  bytes           bigint not null default 0 check (bytes >= 0),
  fill_worker     text check (length(fill_worker) <= 100),
  fill_token      uuid,
  fill_until      timestamptz,
  -- IST day of the last BigQuery fill claim: one a lead a day, set when claimed, whatever the outcome
  fetched_on      date,
  -- back-off after a failed fill
  next_fill_after timestamptz,
  constraint chat_tx_lead_fill_whole check (
    (fill_worker is null) = (fill_token is null) and (fill_token is null) = (fill_until is null))
);

create table private.chat_tx_call (
  call_id       text primary key references private.call (call_id) on delete cascade,
  lead_id       text not null references private.lead (lead_id) on delete cascade,
  transcript_id text not null check (length(transcript_id) between 1 and 128),
  body          text compression pglz not null check (length(body) between 1 and 60000),
  -- character offset of each passage in body (first 0, rising)
  starts        integer[] not null,
  -- seconds into the call where each passage starts; -1 unknown
  at_s          integer[] not null,
  turns         integer not null check (turns between 1 and 5000),
  masker        text not null check (masker ~ '^[a-z0-9._-]{1,20}$'),
  source        text not null check (source in ('analysis', 'bigquery')),
  stored_at     timestamptz not null default now(),
  -- counted in SQL at write (the stored, compressed size), never taken from the worker
  bytes         integer not null check (bytes > 0),
  constraint chat_tx_call_passages check (
    cardinality(starts) between 1 and 200 and cardinality(at_s) = cardinality(starts) and starts[1] = 0)
) with (fillfactor = 100);
create index chat_tx_call_lead_idx on private.chat_tx_call (lead_id);

create table private.chat_tx_miss (
  call_id       text primary key references private.call (call_id) on delete cascade,
  transcript_id text not null check (length(transcript_id) between 1 and 128),
  reason        text not null check (reason in
                  ('not_found', 'masking_refused', 'sql_refused', 'too_long', 'over_query_cap', 'over_fill_cap')),
  retry_after   timestamptz not null
);

create table private.chat_group_cache (
  lead_id     text primary key references private.lead (lead_id) on delete cascade,
  computed_on date not null,
  opts        jsonb not null,
  payload     jsonb,
  computed_at timestamptz
);

-- one row: the last time the group cache was cleared for an erased, removed or deleted lead
create table private.chat_group_cache_reset (
  id       boolean primary key default true check (id),
  reset_at timestamptz not null
);
insert into private.chat_group_cache_reset (id, reset_at) values (true, '-infinity');

comment on table private.chat_tx_call is
  'Masked call transcripts for the lead chat, one row per call in compact form. Read only through the '
  'worker functions keyed by a request; cascades with the lead and the call; pruned by worker.prune_chat_tx.';
comment on table private.chat_group_cache is
  'worker.chat_group''s figures per lead per IST day (a null result too). Pruned by worker.prune_chat.';

alter table private.chat_tx_lead enable row level security;
alter table private.chat_tx_call enable row level security;
alter table private.chat_tx_miss enable row level security;
alter table private.chat_group_cache enable row level security;
alter table private.chat_group_cache_reset enable row level security;
revoke all on private.chat_tx_lead, private.chat_tx_call, private.chat_tx_miss, private.chat_group_cache,
  private.chat_group_cache_reset
  from public, anon, authenticated, service_role;

-- The group cache holds advisor reply summaries copied from other leads (and figures over them):
-- an erased, removed or deleted lead's text must not be served from it. Any such change clears the
-- whole cache (it is one small row per lead asked about today) and moves the reset time, which
-- worker.chat_group compares with each row's computed_at: a row computed before the last reset (a
-- computation that raced with the erasure) is never served and is computed again.
create function private.chat_group_cache_clear()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  delete from private.chat_group_cache;
  update private.chat_group_cache_reset set reset_at = greatest(reset_at, clock_timestamp());
  return null;
end
$$;
revoke all on function private.chat_group_cache_clear() from public, anon, authenticated, service_role;

create trigger chat_group_cache_erasure
  after insert or update on private.erasure_suppression
  for each statement execute function private.chat_group_cache_clear();
create trigger chat_group_cache_lead_removed
  after update of removed_at on private.lead
  for each row when (new.removed_at is distinct from old.removed_at)
  execute function private.chat_group_cache_clear();
create trigger chat_group_cache_lead_deleted
  after delete on private.lead
  for each statement execute function private.chat_group_cache_clear();

-- ---------------------------------------------------------------------------
-- Existing objects: progress steps, ledgers, the flag
-- ---------------------------------------------------------------------------

alter table private.chat_request drop constraint chat_request_progress_check;
alter table private.chat_request add constraint chat_request_progress_check check (progress in
  ('queued', 'reading', 'fetching', 'transcripts', 'asking', 'checking', 'finished'));

-- counts only, no lead id
alter table private.chat_usage
  add column tx_fills       integer not null default 0 check (tx_fills >= 0),
  add column tx_fill_failed integer not null default 0 check (tx_fill_failed >= 0),
  add column tx_bq_bytes    bigint  not null default 0 check (tx_bq_bytes >= 0),
  add column tx_handoff     integer not null default 0 check (tx_handoff >= 0),
  add column tx_evicted     integer not null default 0 check (tx_evicted >= 0);
alter table private.chat_user_day
  add column fills integer not null default 0 check (fills >= 0);
-- the worker's ledger view shows every column of its table (the new ones last; grants stay)
create or replace view worker.chat_usage as select * from private.chat_usage;

-- the switch and the limits: operator-editable, every number clamped by private.chat_tx_conf
insert into private.app_flag (name, value) values ('chat_transcripts', '{
  "use": false, "handoff": false, "fill": false,
  "cap_mb": 12, "db_stop_mb": 455, "recent_days": 10, "unasked_days": 10, "keep_days": 30,
  "lead_max_kb": 300, "user_fills_day": 10}'::jsonb);

-- ---------------------------------------------------------------------------
-- Helpers
-- ---------------------------------------------------------------------------

-- An integer from a JSON value when it is a whole JSON number within [p_lo, p_hi]; else null.
create function private.chat_tx_int(p_value jsonb, p_lo bigint, p_hi bigint)
returns bigint
language sql
immutable
set search_path = ''
as $$
  select case when jsonb_typeof(p_value) = 'number' and (p_value #>> '{}') ~ '^-?[0-9]{1,15}$' then
           case when (p_value #>> '{}')::bigint between p_lo and p_hi then (p_value #>> '{}')::bigint end
         end
$$;

-- The flag chat_transcripts, clamped. A missing or malformed flag means everything off. Booleans
-- must be JSON booleans; a number outside its range is clamped, a value that is not a number takes
-- the default. Also returns the byte figures the functions compare with.
--   use, handoff, fill  false
--   cap_mb              12, 0 to 2000 (MB of 1,048,576 bytes; 0 stores nothing; fractions allowed)
--   db_stop_mb          455, 300 to 100000 (no write while the database is at or above it)
--   recent_days         10, 0 to 30 (the hand-off keeps calls this recent for any lead)
--   unasked_days        10, 1 to 30 (retention of leads nobody asked about)
--   keep_days           30, 7 to 90 (retention after the last question)
--   lead_max_kb         300, 50 to 1000 (per-lead counted size)
--   user_fills_day      10, 0 to 50 (BigQuery fills one person may start per IST day)
create function private.chat_tx_conf()
returns jsonb
language plpgsql
stable
set search_path = ''
as $$
declare
  v      jsonb;
  v_cap  numeric;
  v_stop numeric;
  v_lead integer;
begin
  select f.value into v from private.app_flag f where f.name = 'chat_transcripts';
  if v is null or jsonb_typeof(v) is distinct from 'object' then
    v := '{}'::jsonb;
  end if;
  v_cap := case when jsonb_typeof(v -> 'cap_mb') = 'number'
                then least(greatest((v ->> 'cap_mb')::numeric, 0), 2000) else 12 end;
  v_stop := case when jsonb_typeof(v -> 'db_stop_mb') = 'number'
                 then least(greatest((v ->> 'db_stop_mb')::numeric, 300), 100000) else 455 end;
  v_lead := case when jsonb_typeof(v -> 'lead_max_kb') = 'number'
                 then least(greatest(round((v ->> 'lead_max_kb')::numeric), 50), 1000)::integer else 300 end;
  return jsonb_build_object(
    'use', coalesce((v -> 'use') = 'true'::jsonb, false),
    'handoff', coalesce((v -> 'handoff') = 'true'::jsonb, false),
    'fill', coalesce((v -> 'fill') = 'true'::jsonb, false),
    'cap_mb', v_cap,
    'cap_bytes', floor(v_cap * 1048576)::bigint,
    'db_stop_mb', v_stop,
    'db_stop_bytes', floor(v_stop * 1048576)::bigint,
    'recent_days', case when jsonb_typeof(v -> 'recent_days') = 'number'
                        then least(greatest(round((v ->> 'recent_days')::numeric), 0), 30)::integer else 10 end,
    'unasked_days', case when jsonb_typeof(v -> 'unasked_days') = 'number'
                         then least(greatest(round((v ->> 'unasked_days')::numeric), 1), 30)::integer else 10 end,
    'keep_days', case when jsonb_typeof(v -> 'keep_days') = 'number'
                      then least(greatest(round((v ->> 'keep_days')::numeric), 7), 90)::integer else 30 end,
    'lead_max_kb', v_lead,
    'lead_max_bytes', v_lead::bigint * 1024,
    'user_fills_day', case when jsonb_typeof(v -> 'user_fills_day') = 'number'
                           then least(greatest(round((v ->> 'user_fills_day')::numeric), 0), 50)::integer else 10 end);
end
$$;

-- The database's size, read at most once a minute per session (cached in a session setting).
-- A test replaces this function to reach the stop line on a small database.
create function private.chat_tx_db_bytes()
returns bigint
language plpgsql
volatile
set search_path = ''
as $$
declare
  v_cached text;
  v_now    numeric;
  v_bytes  bigint;
begin
  v_now := extract(epoch from clock_timestamp());
  v_cached := current_setting('hub.chat_tx_db_size', true);
  if v_cached ~ '^[0-9]+(\.[0-9]+)?:[0-9]+$'
     and v_now - split_part(v_cached, ':', 1)::numeric between 0 and 60 then
    return split_part(v_cached, ':', 2)::bigint;
  end if;
  v_bytes := pg_database_size(current_database());
  perform set_config('hub.chat_tx_db_size', v_now::text || ':' || v_bytes::text, false);
  return v_bytes;
end
$$;

-- The request fence and the asker's access, re-checked now with worker.chat_context's rules.
-- null: the request is not running under this worker id with a live lease (nothing happens).
-- {"refused": "scope_lost" | "role"}: the request was refused, counted and logged.
-- Otherwise {lead_id, user_id, question} of the request (inside the database only).
create function private.chat_recheck(p_request_id bigint, p_worker_id text)
returns jsonb
language plpgsql
volatile
set search_path = ''
as $$
declare
  v_row   private.chat_request%rowtype;
  v_ctx   private.access_ctx;
  v_lead  private.lead%rowtype;
  v_roles jsonb;
begin
  select * into v_row from private.chat_request r
   where r.request_id = p_request_id and r.state = 'running' and r.worker_id = p_worker_id
     and r.lease_until > now()
     for update;
  if not found then
    return null;
  end if;

  v_ctx := private.chat_access(v_row.user_id);
  select f.value into v_roles from private.app_flag f where f.name = 'chat_roles';
  select * into v_lead from private.lead l where l.lead_id = v_row.lead_id;
  if v_ctx.app_role = 'none' or not found or not private.in_scope(v_lead, v_ctx) then
    perform private.chat_refuse(v_row.request_id, 'scope_lost', v_ctx);
    return jsonb_build_object('refused', 'scope_lost');
  end if;
  if v_roles is null or jsonb_typeof(v_roles) is distinct from 'array' or not (v_roles ? v_ctx.app_role) then
    perform private.chat_refuse(v_row.request_id, 'role', v_ctx);
    return jsonb_build_object('refused', 'role');
  end if;
  return jsonb_build_object('lead_id', v_row.lead_id, 'user_id', v_row.user_id, 'question', v_row.question);
end
$$;

-- A miss record for one call (insert or replace).
create function private.chat_tx_note_miss(p_call_id text, p_transcript_id text, p_reason text,
                                          p_retry_after timestamptz)
returns void
language sql
volatile
set search_path = ''
as $$
  insert into private.chat_tx_miss as m (call_id, transcript_id, reason, retry_after)
  values (p_call_id, p_transcript_id, p_reason, p_retry_after)
  on conflict (call_id) do update
    set transcript_id = excluded.transcript_id, reason = excluded.reason, retry_after = excluded.retry_after
$$;

-- The lead's row in chat_tx_lead brought in line with its stored calls (created when missing).
create function private.chat_tx_sync_lead(p_lead_id text)
returns void
language sql
volatile
set search_path = ''
as $$
  insert into private.chat_tx_lead as x (lead_id, first_stored_at, newest_call_at, calls_stored, bytes)
  select p_lead_id, min(t.stored_at), max(c.started_at), count(t.call_id), coalesce(sum(t.bytes), 0)
    from private.chat_tx_call t
    left join private.call c on c.call_id = t.call_id
   where t.lead_id = p_lead_id
  on conflict (lead_id) do update set
    first_stored_at = case when excluded.calls_stored = 0 then null
                           else coalesce(x.first_stored_at, excluded.first_stored_at) end,
    newest_call_at = excluded.newest_call_at,
    calls_stored = excluded.calls_stored,
    bytes = excluded.bytes
$$;

-- Deletes whole leads' stored calls until the store's total plus p_need is at most 90% of the
-- cap: leads nobody asked about first (oldest newest call first), then asked leads (oldest last
-- question first). Never p_lead_id, a lead asked about in the last 10 minutes, or a lead with a
-- live fill lease. The lead rows stay (with their fill day). Counted in chat_usage.tx_evicted.
-- The caller holds the store's advisory lock. Returns the number of leads evicted.
create function private.chat_tx_evict(p_lead_id text, p_need bigint)
returns integer
language plpgsql
volatile
set search_path = ''
as $$
declare
  v_conf   jsonb;
  v_now    timestamptz;
  v_total  bigint;
  v_target numeric;
  v_freed  bigint;
  v_n      integer;
  v_l      record;
begin
  v_conf := private.chat_tx_conf();
  v_now := private.now_ist() at time zone 'Asia/Kolkata';
  v_target := (v_conf ->> 'cap_bytes')::bigint * 0.9 - coalesce(p_need, 0);
  select coalesce(sum(t.bytes), 0) into v_total from private.chat_tx_call t;
  v_n := 0;
  for v_l in
    select x.lead_id
      from private.chat_tx_lead x
     where x.lead_id is distinct from p_lead_id
       and exists (select 1 from private.chat_tx_call t where t.lead_id = x.lead_id)
       and (x.last_used_at is null or x.last_used_at < v_now - interval '10 minutes')
       and not coalesce(x.fill_until > now(), false)
     order by (x.last_used_at is null) desc,
              case when x.last_used_at is null then x.newest_call_at end asc nulls last,
              x.last_used_at asc nulls last,
              x.lead_id
  loop
    exit when v_total <= v_target;
    with gone as (
      delete from private.chat_tx_call t where t.lead_id = v_l.lead_id returning t.bytes
    )
    select coalesce(sum(gone.bytes), 0) into v_freed from gone;
    v_total := v_total - v_freed;
    update private.chat_tx_lead x
       set calls_stored = 0, bytes = 0, first_stored_at = null, newest_call_at = null
     where x.lead_id = v_l.lead_id;
    v_n := v_n + 1;
  end loop;
  if v_n > 0 then
    insert into private.chat_usage as u (day, tx_evicted) values (private.today_ist(), v_n)
    on conflict (day) do update set tx_evicted = u.tx_evicted + excluded.tx_evicted;
  end if;
  return v_n;
end
$$;

-- Room in the store for p_need more counted bytes for p_lead_id, under the store's advisory lock
-- (so two writers cannot both pass the cap). {room: ok | db_full | over_cap, evicted}.
--   db_full   the database is at or above db_stop_mb: nothing is stored
--   over_cap  the cap is 0, or the store's total plus p_need still does not fit after eviction
create function private.chat_tx_make_room(p_lead_id text, p_need bigint)
returns jsonb
language plpgsql
volatile
set search_path = ''
as $$
declare
  v_conf  jsonb;
  v_cap   bigint;
  v_total bigint;
  v_ev    integer;
begin
  perform pg_advisory_xact_lock(hashtext('private.chat_tx_store'));
  v_conf := private.chat_tx_conf();
  if private.chat_tx_db_bytes() >= (v_conf ->> 'db_stop_bytes')::bigint then
    return jsonb_build_object('room', 'db_full', 'evicted', 0);
  end if;
  v_cap := (v_conf ->> 'cap_bytes')::bigint;
  if v_cap = 0 then
    return jsonb_build_object('room', 'over_cap', 'evicted', 0);
  end if;
  select coalesce(sum(t.bytes), 0) into v_total from private.chat_tx_call t;
  if v_total + coalesce(p_need, 0) <= v_cap then
    return jsonb_build_object('room', 'ok', 'evicted', 0);
  end if;
  v_ev := private.chat_tx_evict(p_lead_id, p_need);
  select coalesce(sum(t.bytes), 0) into v_total from private.chat_tx_call t;
  return jsonb_build_object('room', case when v_total + coalesce(p_need, 0) <= v_cap then 'ok' else 'over_cap' end,
                            'evicted', v_ev);
end
$$;

-- The checks every stored call passes, shared by both puts. null when the call may be stored for
-- p_lead_id; else the reason:
--   invalid             not {call_id, transcript_id, body (1 to 60,000 characters), starts, at_s,
--                       turns (1 to 5,000), masker}, or the passage arrays do not fit the body
--                       (1 to 200 rising offsets from 0, each inside the body; at_s as long, -1 or more)
--   no_call             no such call
--   other_lead          the call belongs to another lead
--   transcript_changed  the call now has another transcript id (or none)
--   lead_removed        the lead is removed or in erasure_suppression
--   sql_refused         private.chat_mask_basic would change the body
create function private.chat_tx_check_call(p_lead_id text, p_call jsonb)
returns text
language plpgsql
stable
set search_path = ''
as $$
declare
  v_call   private.call%rowtype;
  v_body   text;
  v_starts integer[];
  v_at     integer[];
  v_bad    integer;
  v_lead   private.lead%rowtype;
begin
  if p_call is null or jsonb_typeof(p_call) is distinct from 'object' then
    return 'invalid';
  end if;
  if jsonb_typeof(p_call -> 'call_id') is distinct from 'string'
     or (p_call ->> 'call_id') !~ '^[A-Za-z0-9_-]{1,64}$'
     or jsonb_typeof(p_call -> 'transcript_id') is distinct from 'string'
     or length(p_call ->> 'transcript_id') not between 1 and 128
     or jsonb_typeof(p_call -> 'body') is distinct from 'string'
     or length(p_call ->> 'body') not between 1 and 60000
     or private.chat_tx_int(p_call -> 'turns', 1, 5000) is null
     or jsonb_typeof(p_call -> 'masker') is distinct from 'string'
     or (p_call ->> 'masker') !~ '^[a-z0-9._-]{1,20}$'
     or jsonb_typeof(p_call -> 'starts') is distinct from 'array'
     or jsonb_typeof(p_call -> 'at_s') is distinct from 'array' then
    return 'invalid';
  end if;
  if jsonb_array_length(p_call -> 'starts') not between 1 and 200
     or jsonb_array_length(p_call -> 'at_s') <> jsonb_array_length(p_call -> 'starts') then
    return 'invalid';
  end if;
  v_body := p_call ->> 'body';
  select count(*) filter (where private.chat_tx_int(e.v, 0, 59999) is null),
         array_agg(private.chat_tx_int(e.v, 0, 59999)::integer order by e.n)
    into v_bad, v_starts
    from jsonb_array_elements(p_call -> 'starts') with ordinality as e (v, n);
  if v_bad > 0 or v_starts[1] <> 0 then
    return 'invalid';
  end if;
  if exists (select 1 from generate_subscripts(v_starts, 1) as i
              where i > 1 and v_starts[i] <= v_starts[i - 1])
     or v_starts[cardinality(v_starts)] >= length(v_body) then
    return 'invalid';
  end if;
  select count(*) filter (where private.chat_tx_int(e.v, -1, 1000000) is null),
         array_agg(private.chat_tx_int(e.v, -1, 1000000)::integer order by e.n)
    into v_bad, v_at
    from jsonb_array_elements(p_call -> 'at_s') with ordinality as e (v, n);
  if v_bad > 0 then
    return 'invalid';
  end if;

  select * into v_call from private.call c where c.call_id = p_call ->> 'call_id';
  if not found then
    return 'no_call';
  end if;
  if v_call.lead_id is distinct from p_lead_id then
    return 'other_lead';
  end if;
  if v_call.transcript_id is distinct from (p_call ->> 'transcript_id') then
    return 'transcript_changed';
  end if;
  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found or v_lead.removed_at is not null
     or exists (select 1 from private.erasure_suppression s where s.lead_id = p_lead_id) then
    return 'lead_removed';
  end if;
  if private.chat_mask_basic(v_body) is distinct from v_body then
    return 'sql_refused';
  end if;
  return null;
end
$$;

-- Stores one checked call for p_lead_id (insert or replace), measures its stored size, then
-- checks the per-lead cap and makes room under the store's cap; when either fails, the write is
-- undone. The caller holds the store's advisory lock and has run private.chat_tx_check_call.
-- {result: stored | lead_max | over_cap | db_full, evicted}.
create function private.chat_tx_store_call(p_lead_id text, p_call jsonb, p_source text)
returns jsonb
language plpgsql
volatile
set search_path = ''
as $$
declare
  v_conf       jsonb;
  v_call_id    text;
  v_old        text;
  v_starts     integer[];
  v_at         integer[];
  v_bytes      integer;
  v_lead_bytes bigint;
  v_room       jsonb;
  v_evicted    integer;
begin
  v_conf := private.chat_tx_conf();
  v_call_id := p_call ->> 'call_id';
  select array_agg((e.v #>> '{}')::integer order by e.n) into v_starts
    from jsonb_array_elements(p_call -> 'starts') with ordinality as e (v, n);
  select array_agg((e.v #>> '{}')::integer order by e.n) into v_at
    from jsonb_array_elements(p_call -> 'at_s') with ordinality as e (v, n);
  select t.lead_id into v_old from private.chat_tx_call t where t.call_id = v_call_id;
  v_evicted := 0;
  begin
    insert into private.chat_tx_call as t (call_id, lead_id, transcript_id, body, starts, at_s, turns, masker,
                                           source, stored_at, bytes)
    values (v_call_id, p_lead_id, p_call ->> 'transcript_id', p_call ->> 'body', v_starts, v_at,
            (p_call ->> 'turns')::integer, p_call ->> 'masker', p_source, now(),
            octet_length(p_call ->> 'body') + 1000)
    on conflict (call_id) do update set
      lead_id = excluded.lead_id, transcript_id = excluded.transcript_id, body = excluded.body,
      starts = excluded.starts, at_s = excluded.at_s, turns = excluded.turns, masker = excluded.masker,
      source = excluded.source, stored_at = excluded.stored_at, bytes = excluded.bytes;
    -- the stored (compressed) size, measured in SQL
    select pg_column_size(t.body) + pg_column_size(t.starts) + pg_column_size(t.at_s) + 300 into v_bytes
      from private.chat_tx_call t where t.call_id = v_call_id;
    update private.chat_tx_call t set bytes = v_bytes where t.call_id = v_call_id;
    select coalesce(sum(t.bytes), 0) into v_lead_bytes from private.chat_tx_call t where t.lead_id = p_lead_id;
    if v_lead_bytes > (v_conf ->> 'lead_max_bytes')::bigint then
      raise exception using errcode = 'PH001', message = 'lead_max';
    end if;
    v_room := private.chat_tx_make_room(p_lead_id, 0);
    if v_room ->> 'room' <> 'ok' then
      raise exception using errcode = 'PH001', message = v_room ->> 'room';
    end if;
    v_evicted := (v_room ->> 'evicted')::integer;
  exception when sqlstate 'PH001' then
    return jsonb_build_object('result', sqlerrm, 'evicted', 0);
  end;
  delete from private.chat_tx_miss m where m.call_id = v_call_id;
  perform private.chat_tx_sync_lead(p_lead_id);
  if v_old is not null and v_old <> p_lead_id then
    perform private.chat_tx_sync_lead(v_old);
  end if;
  return jsonb_build_object('result', 'stored', 'evicted', v_evicted);
end
$$;

-- ---------------------------------------------------------------------------
-- private.chat_status, recreated: the body of 20261213002000 plus the key transcripts (true when
-- the flag's use is on and the worker's status row says tx_on)
-- ---------------------------------------------------------------------------
create or replace function private.chat_status(v private.access_ctx)
returns jsonb
language plpgsql
stable
set search_path = ''
as $$
declare
  v_roles     jsonb;
  v_detail    jsonb;
  v_has_row   boolean;
  v_flag      jsonb;
  v_now       timestamptz;
  v_today     date;
  v_time      time;
  v_start     time;
  v_stop      time;
  v_last      time;
  v_beat      timestamptz;
  v_until     timestamptz;
  v_paused    timestamptz;
  v_pause_set boolean;
  v_day_max   integer;
  v_user_max  integer;
  v_queue_max integer;
  v_ran_day   bigint;
  v_open_all  bigint;
  v_queued    bigint;
  v_user_ran  bigint;
  v_user_open bigint;
  v_pending   text;
  v_reason    text;
  v_opens     timestamptz;
  v_wait      integer;
  v_tx        boolean;
begin
  v_now := private.now_ist() at time zone 'Asia/Kolkata';
  v_today := private.today_ist();
  v_time := private.now_ist()::time;

  select f.value into v_roles from private.app_flag f where f.name = 'chat_roles';
  select s.detail into v_detail from private.sync_state s where s.lane = 'analysis' and s.source = 'chat';
  v_has_row := found;
  if v_detail is null or jsonb_typeof(v_detail) is distinct from 'object' then
    v_detail := '{}'::jsonb;
  end if;

  v_day_max := case
    when jsonb_typeof(v_detail -> 'day_max') = 'number' and (v_detail ->> 'day_max') ~ '^[0-9]{1,6}$'
         and (v_detail ->> 'day_max')::integer <= 2000 then (v_detail ->> 'day_max')::integer
    else 100 end;
  v_user_max := case
    when jsonb_typeof(v_detail -> 'user_day_max') = 'number' and (v_detail ->> 'user_day_max') ~ '^[0-9]{1,6}$'
         and (v_detail ->> 'user_day_max')::integer <= 100 then (v_detail ->> 'user_day_max')::integer
    else 20 end;
  v_queue_max := case
    when jsonb_typeof(v_detail -> 'queue_max') = 'number' and (v_detail ->> 'queue_max') ~ '^[0-9]{1,6}$'
         and (v_detail ->> 'queue_max')::integer between 1 and 100 then (v_detail ->> 'queue_max')::integer
    else 20 end;
  v_start := case when (v_detail ->> 'work_start') ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'
                  then (v_detail ->> 'work_start')::time else time '08:00' end;
  v_stop := case when (v_detail ->> 'work_stop') ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'
                 then (v_detail ->> 'work_stop')::time else time '22:00' end;
  v_last := case when (v_detail ->> 'last_claim_at') ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'
                 then (v_detail ->> 'last_claim_at')::time else v_stop - interval '3 minutes' end;
  if jsonb_typeof(v_detail -> 'beat_at') = 'string' then
    begin
      v_beat := (v_detail ->> 'beat_at')::timestamptz;
    exception when others then
      v_beat := null;
    end;
  end if;
  if jsonb_typeof(v_detail -> 'until') = 'string' then
    begin
      v_until := (v_detail ->> 'until')::timestamptz;
    exception when others then
      v_until := null;
    end;
  end if;

  -- the pause flag as the worker reads it: a timestamp pauses until then; any other set value
  -- (not missing, not JSON null) pauses with no end
  select f.value into v_flag from private.app_flag f where f.name = 'codex_paused_until';
  v_pause_set := false;
  if v_flag is not null and jsonb_typeof(v_flag) = 'string' then
    begin
      v_paused := (v_flag #>> '{}')::timestamptz;
      v_pause_set := v_paused > v_now;
    exception when others then
      v_paused := null;
      v_pause_set := true;
    end;
  elsif v_flag is not null and jsonb_typeof(v_flag) is distinct from 'null' then
    v_pause_set := true;
  end if;

  select coalesce(sum(u.ran), 0) into v_ran_day from private.chat_usage u where u.day = v_today;
  select count(*), count(*) filter (where r.state = 'queued') into v_open_all, v_queued
    from private.chat_request r where r.state in ('queued', 'running');
  select coalesce(sum(d.ran), 0) into v_user_ran
    from private.chat_user_day d where d.user_id = v.user_id and d.day = v_today;
  select count(*), max(r.lead_id) into v_user_open, v_pending
    from private.chat_request r where r.user_id = v.user_id and r.state in ('queued', 'running');
  if v_pending is not null then
    select l.lead_id into v_pending from private.lead l where l.lead_id = v_pending and private.in_scope(l, v);
    if not found then
      v_pending := null;
    end if;
  end if;

  if v_roles is null or jsonb_typeof(v_roles) is distinct from 'array' or v.app_role is null
     or not (v_roles ? v.app_role) then
    v_reason := 'role';
  elsif not v_has_row or (v_detail -> 'on') is distinct from 'true'::jsonb then
    v_reason := 'off';
  elsif not (v_time >= v_start and v_time < v_stop) then
    v_reason := 'hours';
    v_opens := (case when v_time < v_start then v_today else v_today + 1 end + v_start)
               at time zone 'Asia/Kolkata';
  elsif v_time >= v_last then
    v_reason := 'closing';
    v_opens := ((v_today + 1) + v_start) at time zone 'Asia/Kolkata';
  elsif v_beat is null or v_beat < v_now - interval '120 seconds' then
    v_reason := 'worker_down';
  elsif jsonb_typeof(v_detail -> 'reason') = 'string' then
    if (v_detail ->> 'reason') in ('floor', 'paused', 'unread') then
      v_reason := v_detail ->> 'reason';
    else
      v_reason := 'worker_down';
      v_until := null;
    end if;
  elsif v_pause_set then
    v_reason := 'paused';
    v_until := v_paused;
  elsif v_ran_day + v_open_all >= v_day_max then
    v_reason := 'day_cap';
    v_opens := ((v_today + 1) + v_start) at time zone 'Asia/Kolkata';
  elsif v_user_ran + v_user_open >= v_user_max then
    v_reason := 'user_day_cap';
  elsif v_user_open > 0 then
    v_reason := 'one_at_a_time';
  elsif v_queued >= v_queue_max then
    v_reason := 'busy';
  end if;

  if v_reason is null or v_reason not in ('floor', 'paused', 'unread') then
    v_until := null;
  end if;

  select case when count(*) >= 5
              then round(percentile_cont(0.5) within group (
                     order by extract(epoch from r.finished_at - r.asked_at)))::integer end
    into v_wait
    from private.chat_request r
   where r.state = 'done' and r.asked_at >= (v_today::timestamp at time zone 'Asia/Kolkata');

  -- transcripts: the flag's use is on and the worker says it reads them
  v_tx := (private.chat_tx_conf() -> 'use') = 'true'::jsonb and (v_detail -> 'tx_on') = 'true'::jsonb;

  return jsonb_build_object(
    'available', v_reason is null,
    'reason', v_reason,
    'until', v_until,
    'opens_at', v_opens,
    'user_left_today', greatest(0, v_user_max - v_user_ran - v_user_open),
    'user_day_max', v_user_max,
    'typical_wait_s', v_wait,
    'pending_lead_id', v_pending,
    'transcripts', coalesce(v_tx, false));
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_heartbeat, recreated: the body of 20261213002000 accepting the two new steps
-- ---------------------------------------------------------------------------
-- p_lease_s 30 to 600; p_progress null or reading, fetching, transcripts, asking, checking
-- (progress_at moves with it); p_detail null or an object of at most 512 bytes. Returns
-- {held, cancel_requested}; held false when the fence is lost. cancel_requested is always false.
create or replace function worker.chat_heartbeat(
  p_request_id bigint,
  p_worker_id text,
  p_lease_s integer,
  p_progress text default null,
  p_detail jsonb default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
begin
  if p_lease_s is null or p_lease_s not between 30 and 600 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_lease_s';
  end if;
  if p_progress is not null and p_progress not in ('reading', 'fetching', 'transcripts', 'asking', 'checking') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_progress';
  end if;
  if p_detail is not null and (jsonb_typeof(p_detail) is distinct from 'object' or pg_column_size(p_detail) > 512) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_detail';
  end if;

  update private.chat_request r
     set lease_until = now() + make_interval(secs => p_lease_s),
         progress = coalesce(p_progress, r.progress),
         progress_at = case when p_progress is not null then now() else r.progress_at end,
         progress_detail = coalesce(p_detail, r.progress_detail)
   where r.request_id = p_request_id and r.state = 'running' and r.worker_id = p_worker_id;
  return jsonb_build_object('held', found, 'cancel_requested', false);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_group, recreated: cached per lead per IST day
-- ---------------------------------------------------------------------------
-- Same argument checks, fence and access re-check as before, all BEFORE the cache is read (null
-- when the fence is lost; {"refused": reason} after refusing the request). Then the cached payload
-- when it was computed today (IST) with the same options; otherwise private.chat_cohort's group,
-- with private.chat_peer_replies under peer_replies when a group exists, is computed and cached
-- (a null result too, so a lead without a group is not recomputed all day). The flag
-- chat_peer_replies is read on every call: unless it is JSON true, peer_replies is removed from
-- what is returned.
create or replace function worker.chat_group(p_request_id bigint, p_worker_id text, p_opts jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_row   private.chat_request%rowtype;
  v_ctx   private.access_ctx;
  v_lead  private.lead%rowtype;
  v_roles jsonb;
  v_min   integer;
  v_cell  integer;
  v_opts  jsonb;
  v_today date;
  v_group jsonb;
  v_hit   boolean;
  v_at    timestamptz;
begin
  if p_opts is not null and jsonb_typeof(p_opts) is distinct from 'object' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_opts';
  end if;
  v_min := 30;
  v_cell := 10;
  if p_opts ? 'min' then
    if jsonb_typeof(p_opts -> 'min') is distinct from 'number' or (p_opts ->> 'min') !~ '^[0-9]{1,3}$'
       or (p_opts ->> 'min')::integer not between 20 and 500 then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'min';
    end if;
    v_min := (p_opts ->> 'min')::integer;
  end if;
  if p_opts ? 'cell' then
    if jsonb_typeof(p_opts -> 'cell') is distinct from 'number' or (p_opts ->> 'cell') !~ '^[0-9]{1,3}$'
       or (p_opts ->> 'cell')::integer not between 5 and 100 then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'cell';
    end if;
    v_cell := (p_opts ->> 'cell')::integer;
  end if;

  select * into v_row from private.chat_request r
   where r.request_id = p_request_id and r.state = 'running' and r.worker_id = p_worker_id;
  if not found then
    return null;
  end if;

  v_ctx := private.chat_access(v_row.user_id);
  select f.value into v_roles from private.app_flag f where f.name = 'chat_roles';
  select * into v_lead from private.lead l where l.lead_id = v_row.lead_id;
  if v_ctx.app_role = 'none' or not found or not private.in_scope(v_lead, v_ctx) then
    perform private.chat_refuse(v_row.request_id, 'scope_lost', v_ctx);
    return jsonb_build_object('refused', 'scope_lost');
  end if;
  if v_roles is null or jsonb_typeof(v_roles) is distinct from 'array' or not (v_roles ? v_ctx.app_role) then
    perform private.chat_refuse(v_row.request_id, 'role', v_ctx);
    return jsonb_build_object('refused', 'role');
  end if;

  v_opts := jsonb_build_object('min', v_min, 'cell', v_cell);
  v_today := private.today_ist();
  -- never a row computed before the last erasure, removal or deletion of any lead
  select g.payload, true into v_group, v_hit
    from private.chat_group_cache g
   where g.lead_id = v_lead.lead_id and g.computed_on = v_today and g.opts = v_opts
     and g.computed_at > (select r.reset_at from private.chat_group_cache_reset r);
  if not coalesce(v_hit, false) then
    v_at := clock_timestamp();  -- before the peers are read
    v_group := private.chat_cohort(v_lead.lead_id, v_min, v_cell);
    if v_group is not null then
      v_group := v_group || jsonb_build_object(
        'peer_replies', private.chat_peer_replies(v_lead.lead_id, v_group -> 'basis', v_cell));
    end if;
    insert into private.chat_group_cache as g (lead_id, computed_on, opts, payload, computed_at)
    values (v_lead.lead_id, v_today, v_opts, v_group, v_at)
    on conflict (lead_id) do update set
      computed_on = excluded.computed_on, opts = excluded.opts, payload = excluded.payload,
      computed_at = excluded.computed_at;
  end if;

  if v_group is not null
     and not exists (select 1 from private.app_flag f where f.name = 'chat_peer_replies' and f.value = 'true'::jsonb) then
    v_group := v_group - 'peer_replies';
  end if;
  return v_group;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.prune_chat, recreated: the body of 20261213002000 plus the group cache
-- ---------------------------------------------------------------------------
-- Deletes finished questions asked before the start of the IST day p_keep_days (3 to 90; anything
-- else, null included, raises invalid_argument and deletes nothing) before today, per-user day rows
-- older than 35 days, ledger rows older than 400 days and group cache rows computed more than two
-- IST days ago. Never an open question. Returns the counts.
create or replace function worker.prune_chat(p_keep_days integer)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_today   date;
  v_request bigint;
  v_user    bigint;
  v_usage   bigint;
  v_cache   bigint;
begin
  if p_keep_days is null or p_keep_days < 3 or p_keep_days > 90 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_keep_days';
  end if;
  v_today := private.today_ist();
  delete from private.chat_request r
   where r.asked_at < ((v_today - p_keep_days)::timestamp at time zone 'Asia/Kolkata')
     and r.state not in ('queued', 'running');
  get diagnostics v_request = row_count;
  delete from private.chat_user_day d where d.day < v_today - 35;
  get diagnostics v_user = row_count;
  delete from private.chat_usage u where u.day < v_today - 400;
  get diagnostics v_usage = row_count;
  delete from private.chat_group_cache g where g.computed_on < v_today - 2;
  get diagnostics v_cache = row_count;
  return jsonb_build_object('chat_request', v_request, 'chat_user_day', v_user, 'chat_usage', v_usage,
                            'chat_group_cache', v_cache);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_tx_plan: which calls of the request's lead are stored, which are missing, and
-- whether this request may fetch them
-- ---------------------------------------------------------------------------
-- p_opts: {"masker": the worker's masking version (required), "fill_max_calls": 1 to 100, default
-- 40}. Fenced and access re-checked (null; {"refused": reason}). With the flag's use off nothing is
-- written and fill is off. Otherwise the lead's chat_tx_lead row is created or its last_used_at
-- set (so it is not evicted while in use), and fill is decided, first match wins:
--   none      no call is missing
--   off       the flag's fill is off
--   busy      another request holds the lead's fill lease
--   today     the lead was already claimed for a fill this IST day (whatever the outcome)
--   later     a failed fill's back-off has not passed
--   user_cap  the asker started user_fills_day fills today
--   db_full   the database is at or above db_stop_mb, or the cap is 0
--   claimed   this request now holds the lease (300 s): fetched_on is today, the asker's fills + 1
-- A call is missing when it has a transcript id, no stored row with that transcript id and masker,
-- and no live miss record; missing lists the newest fill_max_calls of them; skipped counts the rest
-- by reason (live miss reasons, over_fill_cap for the calls past fill_max_calls).
-- Returns {conf: {use, fill}, calls_total, stored, missing: [{call_id, transcript_id, call_no,
-- started_at, source_call_at, approx}], skipped: {reason: n}, fill} plus fill_token and lead_key
-- (the lead id, which the transcript source is keyed by) only when fill is claimed.
create function worker.chat_tx_plan(p_request_id bigint, p_worker_id text, p_opts jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_masker  text;
  v_max     integer;
  v_chk     jsonb;
  v_lead    text;
  v_user    uuid;
  v_conf    jsonb;
  v_use     boolean;
  v_today   date;
  v_now     timestamptz;
  v_total   integer;
  v_stored  integer;
  v_n_miss  integer;
  v_missing jsonb;
  v_skipped jsonb;
  v_tx      private.chat_tx_lead%rowtype;
  v_fills   integer;
  v_fill    text;
  v_token   uuid;
begin
  if p_opts is null or jsonb_typeof(p_opts) is distinct from 'object' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_opts';
  end if;
  if jsonb_typeof(p_opts -> 'masker') is distinct from 'string' or (p_opts ->> 'masker') !~ '^[a-z0-9._-]{1,20}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'masker';
  end if;
  v_masker := p_opts ->> 'masker';
  v_max := 40;
  if p_opts ? 'fill_max_calls' then
    v_max := private.chat_tx_int(p_opts -> 'fill_max_calls', 1, 100);
    if v_max is null then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'fill_max_calls';
    end if;
  end if;

  v_chk := private.chat_recheck(p_request_id, p_worker_id);
  if v_chk is null or v_chk ? 'refused' then
    return v_chk;
  end if;
  v_lead := v_chk ->> 'lead_id';
  v_user := (v_chk ->> 'user_id')::uuid;
  v_conf := private.chat_tx_conf();
  v_use := (v_conf ->> 'use')::boolean;
  v_today := private.today_ist();
  v_now := private.now_ist() at time zone 'Asia/Kolkata';

  with c as (
    select c.call_id, c.transcript_id, c.call_no, c.started_at,
           exists (select 1 from private.chat_tx_call t
                    where t.call_id = c.call_id and t.lead_id = c.lead_id and t.transcript_id = c.transcript_id
                      and t.masker = v_masker) as stored,
           (select m.reason from private.chat_tx_miss m
             where m.call_id = c.call_id and m.transcript_id = c.transcript_id and m.retry_after > v_now) as miss
      from private.call c
     where c.lead_id = v_lead and c.transcript_id is not null
  ),
  w as (
    select c.*, row_number() over (order by c.started_at desc, c.call_id desc) as rn
      from c
     where not c.stored and c.miss is null
  )
  select (select count(*) from c),
         (select count(*) from c where c.stored),
         (select count(*) from w),
         coalesce((select jsonb_agg(jsonb_build_object(
                            'call_id', w.call_id,
                            'transcript_id', w.transcript_id,
                            'call_no', w.call_no,
                            'started_at', w.started_at,
                            'source_call_at', coalesce(s.source_call_at, w.started_at),
                            'approx', s.source_call_at is null)
                          order by w.rn)
                     from w
                     left join private.transcript_seen s on s.call_id = w.call_id and s.transcript_id = w.transcript_id
                    where w.rn <= v_max), '[]'::jsonb),
         coalesce((select jsonb_object_agg(k.reason, k.n)
                     from (select x.reason, count(*) as n
                             from (select c.miss as reason from c where not c.stored and c.miss is not null
                                   union all
                                   select 'over_fill_cap' from w where w.rn > v_max) as x
                            group by x.reason) as k), '{}'::jsonb)
    into v_total, v_stored, v_n_miss, v_missing, v_skipped;

  if not v_use then
    v_fill := 'off';
  else
    -- the row lock taken here serialises two plans of the same lead: the second sees the first's lease
    insert into private.chat_tx_lead as x (lead_id, last_used_at) values (v_lead, v_now)
    on conflict (lead_id) do update set last_used_at = excluded.last_used_at
    returning x.* into v_tx;
    if v_n_miss = 0 then
      v_fill := 'none';
    elsif not (v_conf ->> 'fill')::boolean then
      v_fill := 'off';
    elsif coalesce(v_tx.fill_until > now(), false) then
      v_fill := 'busy';
    elsif v_tx.fetched_on = v_today then
      v_fill := 'today';
    elsif coalesce(v_tx.next_fill_after > v_now, false) then
      v_fill := 'later';
    else
      select coalesce(sum(d.fills), 0) into v_fills
        from private.chat_user_day d where d.user_id = v_user and d.day = v_today;
      if v_fills >= (v_conf ->> 'user_fills_day')::integer then
        v_fill := 'user_cap';
      elsif (v_conf ->> 'cap_bytes')::bigint = 0
            or private.chat_tx_db_bytes() >= (v_conf ->> 'db_stop_bytes')::bigint then
        v_fill := 'db_full';
      else
        v_token := gen_random_uuid();
        update private.chat_tx_lead x
           set fill_worker = p_worker_id, fill_token = v_token, fill_until = now() + interval '300 seconds',
               fetched_on = v_today
         where x.lead_id = v_lead;
        insert into private.chat_user_day as d (user_id, day, fills) values (v_user, v_today, 1)
        on conflict (user_id, day) do update set fills = d.fills + 1;
        v_fill := 'claimed';
      end if;
    end if;
  end if;

  return jsonb_build_object(
    'conf', jsonb_build_object('use', v_use, 'fill', (v_conf ->> 'fill')::boolean),
    'calls_total', v_total,
    'stored', v_stored,
    'missing', v_missing,
    'skipped', v_skipped,
    'fill', v_fill)
    || case when v_fill = 'claimed' then jsonb_build_object('fill_token', v_token, 'lead_key', v_lead)
            else '{}'::jsonb end;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_tx_put: masked calls fetched by a claimed fill
-- ---------------------------------------------------------------------------
-- Fenced (null when the request is not running under this worker id with a live lease, or when
-- p_fill_token is not the request lead's live fill lease held by this worker id). p_calls: an
-- array of at most 10 {call_id, transcript_id, body, starts, at_s, turns, masker}; any other key
-- (a size, a lead) is ignored. Newest call first, each call passes private.chat_tx_check_call for
-- the request's lead (taken from the request row, never from the worker), then the per-lead cap
-- and the store's cap (eviction) under the store's advisory lock. A body the SQL patterns would
-- change is refused (sql_refused) and recorded as a miss until its transcript changes; a call that
-- does not fit is recorded as over_fill_cap for a day.
-- Returns {stored, refused: {reason: n}, over_cap, db_full, evicted}; reasons: invalid, no_call,
-- other_lead, transcript_changed, lead_removed, sql_refused, lead_max, over_cap, db_full.
create function worker.chat_tx_put(p_request_id bigint, p_worker_id text, p_fill_token uuid, p_calls jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_row     private.chat_request%rowtype;
  v_tx      private.chat_tx_lead%rowtype;
  v_conf    jsonb;
  v_now     timestamptz;
  v_call    jsonb;
  v_reason  text;
  v_res     jsonb;
  v_stored  integer;
  v_evicted integer;
  v_over    boolean;
  v_full    boolean;
  v_refused jsonb;
begin
  if p_fill_token is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_fill_token';
  end if;
  if p_calls is null or jsonb_typeof(p_calls) is distinct from 'array' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_calls';
  end if;
  if jsonb_array_length(p_calls) > 10 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_calls';
  end if;

  select * into v_row from private.chat_request r
   where r.request_id = p_request_id and r.state = 'running' and r.worker_id = p_worker_id
     and r.lease_until > now();
  if not found then
    return null;
  end if;
  -- the store's lock before any lead row, as every other writer takes them (no deadlock)
  perform pg_advisory_xact_lock(hashtext('private.chat_tx_store'));
  select * into v_tx from private.chat_tx_lead x
   where x.lead_id = v_row.lead_id and x.fill_token = p_fill_token and x.fill_worker = p_worker_id
     and x.fill_until > now()
     for update;
  if not found then
    return null;
  end if;

  v_conf := private.chat_tx_conf();
  v_now := private.now_ist() at time zone 'Asia/Kolkata';
  v_stored := 0;
  v_evicted := 0;
  v_over := false;
  v_refused := '{}'::jsonb;
  v_full := private.chat_tx_db_bytes() >= (v_conf ->> 'db_stop_bytes')::bigint;

  for v_call in
    select e.v
      from jsonb_array_elements(p_calls) with ordinality as e (v, n)
      left join private.call c on jsonb_typeof(e.v) = 'object' and c.call_id = e.v ->> 'call_id'
     order by c.started_at desc nulls last, e.n
  loop
    v_reason := private.chat_tx_check_call(v_row.lead_id, v_call);
    if v_reason is null and v_full then
      v_reason := 'db_full';
    end if;
    if v_reason is null then
      v_res := private.chat_tx_store_call(v_row.lead_id, v_call, 'bigquery');
      v_reason := nullif(v_res ->> 'result', 'stored');
      v_evicted := v_evicted + (v_res ->> 'evicted')::integer;
    end if;
    if v_reason is null then
      v_stored := v_stored + 1;
      continue;
    end if;
    v_refused := jsonb_set(v_refused, array[v_reason],
                           to_jsonb(coalesce((v_refused ->> v_reason)::integer, 0) + 1));
    if v_reason = 'sql_refused' then
      perform private.chat_tx_note_miss(v_call ->> 'call_id', v_call ->> 'transcript_id', 'sql_refused',
                                        'infinity'::timestamptz);
    elsif v_reason in ('over_cap', 'lead_max') then
      v_over := v_over or v_reason = 'over_cap';
      perform private.chat_tx_note_miss(v_call ->> 'call_id', v_call ->> 'transcript_id', 'over_fill_cap',
                                        v_now + interval '1 day');
    elsif v_reason = 'db_full' then
      v_full := true;
    end if;
  end loop;

  return jsonb_build_object('stored', v_stored, 'refused', v_refused, 'over_cap', v_over, 'db_full', v_full,
                            'evicted', v_evicted);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_tx_fill_done: the end of a claimed fill
-- ---------------------------------------------------------------------------
-- Fenced like worker.chat_tx_put, except that the fill lease may have run out: the token must
-- still be the lead's. false when either fails (the lease then expires by itself).
-- p_result: {"failed": true when the fetch failed (budget, source error, timeout),
--            "bq_bytes": bytes billed (0 to 10^14; "bytes_billed" is read when it is absent),
--            "misses": [{"call_id", "transcript_id", "reason"}],
--            or per reason "not_found" | "masking_refused" | "over_query_cap" | "over_fill_cap" |
--            "too_long": [{"call_id", "transcript_id"} or a call id string]}.
-- Only calls of the request's lead, with that transcript id (the call's current one when absent),
-- not already stored, are recorded (at most 400 entries read): not_found for 7 days,
-- masking_refused until the transcript changes, the others for a day. A failed fill sets
-- next_fill_after (30 minutes). Releases the lease; adds tx_fills, tx_fill_failed and tx_bq_bytes
-- to today's chat_usage. Returns true.
create function worker.chat_tx_fill_done(p_request_id bigint, p_worker_id text, p_fill_token uuid, p_result jsonb)
returns boolean
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_res    jsonb;
  v_failed boolean;
  v_bytes  bigint;
  v_row    private.chat_request%rowtype;
  v_tx     private.chat_tx_lead%rowtype;
  v_now    timestamptz;
  v_m      record;
begin
  if p_fill_token is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_fill_token';
  end if;
  v_res := coalesce(p_result, '{}'::jsonb);
  if jsonb_typeof(v_res) is distinct from 'object' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_result';
  end if;
  v_failed := coalesce((v_res -> 'failed') = 'true'::jsonb, false);
  v_bytes := coalesce(private.chat_tx_int(v_res -> 'bq_bytes', 0, 100000000000000),
                      private.chat_tx_int(v_res -> 'bytes_billed', 0, 100000000000000), 0);

  select * into v_row from private.chat_request r
   where r.request_id = p_request_id and r.state = 'running' and r.worker_id = p_worker_id
     and r.lease_until > now();
  if not found then
    return false;
  end if;
  select * into v_tx from private.chat_tx_lead x
   where x.lead_id = v_row.lead_id and x.fill_token = p_fill_token and x.fill_worker = p_worker_id
     for update;
  if not found then
    return false;
  end if;
  v_now := private.now_ist() at time zone 'Asia/Kolkata';

  for v_m in
    with raw as (
      select e.v, e.v ->> 'reason' as reason, 0 as src, e.n
        from jsonb_array_elements(case when jsonb_typeof(v_res -> 'misses') = 'array'
                                       then v_res -> 'misses' else '[]'::jsonb end) with ordinality as e (v, n)
      union all
      select e.v, k.reason, k.ord, e.n
        from unnest(array['not_found', 'masking_refused', 'over_query_cap', 'over_fill_cap', 'too_long'])
             with ordinality as k (reason, ord)
       cross join lateral jsonb_array_elements(case when jsonb_typeof(v_res -> k.reason) = 'array'
                                                    then v_res -> k.reason else '[]'::jsonb end)
             with ordinality as e (v, n)
    ),
    item as (
      select case jsonb_typeof(r.v) when 'string' then r.v #>> '{}'
                                    when 'object' then r.v ->> 'call_id' end as call_id,
             case when jsonb_typeof(r.v) = 'object' then r.v ->> 'transcript_id' end as transcript_id,
             r.reason, r.src, r.n
        from raw r
       order by r.src, r.n
       limit 400
    )
    select distinct on (c.call_id) c.call_id, c.transcript_id, i.reason
      from item i
      join private.call c on c.call_id = i.call_id
     where c.lead_id = v_row.lead_id and c.transcript_id is not null
       and (i.transcript_id is null or i.transcript_id = c.transcript_id)
       and i.reason in ('not_found', 'masking_refused', 'over_query_cap', 'over_fill_cap', 'too_long')
       and not exists (select 1 from private.chat_tx_call t
                        where t.call_id = c.call_id and t.lead_id = c.lead_id and t.transcript_id = c.transcript_id)
     order by c.call_id, i.src, i.n
  loop
    perform private.chat_tx_note_miss(v_m.call_id, v_m.transcript_id, v_m.reason,
      case v_m.reason when 'not_found' then v_now + interval '7 days'
                      when 'masking_refused' then 'infinity'::timestamptz
                      else v_now + interval '1 day' end);
  end loop;

  update private.chat_tx_lead x
     set fill_worker = null, fill_token = null, fill_until = null,
         next_fill_after = case when v_failed then v_now + interval '30 minutes' else x.next_fill_after end
   where x.lead_id = v_row.lead_id;
  insert into private.chat_usage as u (day, tx_fills, tx_fill_failed, tx_bq_bytes)
  values (private.today_ist(), 1, case when v_failed then 1 else 0 end, v_bytes)
  on conflict (day) do update set
    tx_fills = u.tx_fills + 1,
    tx_fill_failed = u.tx_fill_failed + excluded.tx_fill_failed,
    tx_bq_bytes = u.tx_bq_bytes + excluded.tx_bq_bytes;
  return true;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_transcript: the request lead's call index and ranked passages
-- ---------------------------------------------------------------------------
-- p_opts: {"call_nos": at most 5 call numbers (1 to 100000) the question names, "max_chars":
-- 10000 to 200000, default 60000}. Fenced and access re-checked (null; {"refused": reason}).
-- Writes nothing. Stored rows are read only for the request's lead and only while the call still
-- belongs to it with the same transcript id; with the flag's use off nothing stored is read.
-- calls: every call of the lead (the newest 500), oldest first, {call_id, call_no, started_at,
--   duration_ms, connected, stored, parts, chars, missing_reason}; missing_reason null when
--   stored, no_transcript, a live miss reason, or not_loaded.
-- passages: {call_id, call_no, started_at, seq (1-based), at_s, text, rank}, ranked by ts_rank_cd
--   against an OR of the lexemes of the request's own stored question (at most 30; rank 0 when it
--   has none); ordered named calls first, then rank, then newer call, then position; cut where the
--   running total of text passes max_chars.
-- Returns {calls, passages, stored_calls, total_calls}. No lead id.
create function worker.chat_transcript(p_request_id bigint, p_worker_id text, p_opts jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_named  integer[];
  v_max    integer;
  v_bad    integer;
  v_chk    jsonb;
  v_lead   text;
  v_use    boolean;
  v_now    timestamptz;
  v_qtext  text;
  v_query  tsquery;
  v_total  integer;
  v_stored integer;
  v_calls  jsonb;
  v_pass   jsonb;
begin
  if p_opts is not null and jsonb_typeof(p_opts) is distinct from 'object' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_opts';
  end if;
  v_named := '{}'::integer[];
  v_max := 60000;
  if p_opts ? 'call_nos' then
    if jsonb_typeof(p_opts -> 'call_nos') is distinct from 'array' then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'call_nos';
    end if;
    if jsonb_array_length(p_opts -> 'call_nos') > 5 then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'call_nos';
    end if;
    select count(*) filter (where private.chat_tx_int(e.v, 1, 100000) is null),
           coalesce(array_agg(private.chat_tx_int(e.v, 1, 100000)::integer), '{}'::integer[])
      into v_bad, v_named
      from jsonb_array_elements(p_opts -> 'call_nos') as e (v);
    if v_bad > 0 then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'call_nos';
    end if;
  end if;
  if p_opts ? 'max_chars' then
    v_max := private.chat_tx_int(p_opts -> 'max_chars', 10000, 200000);
    if v_max is null then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'max_chars';
    end if;
  end if;

  v_chk := private.chat_recheck(p_request_id, p_worker_id);
  if v_chk is null or v_chk ? 'refused' then
    return v_chk;
  end if;
  v_lead := v_chk ->> 'lead_id';
  v_use := (private.chat_tx_conf() ->> 'use')::boolean;
  v_now := private.now_ist() at time zone 'Asia/Kolkata';

  -- the question's own lexemes, never parsed again (no second stemming)
  select string_agg(quote_literal(x.lexeme), ' | ')
    into v_qtext
    from (select l.lexeme
            from unnest(to_tsvector('english', coalesce(v_chk ->> 'question', ''))) as l
           where l.lexeme ~ '^[[:alnum:]]+$'
           order by l.lexeme
           limit 30) as x;
  if v_qtext is not null then
    v_query := v_qtext::tsquery;
  end if;

  select count(*) into v_total from private.call c where c.lead_id = v_lead;

  select coalesce(jsonb_agg(jsonb_build_object(
           'call_id', c.call_id,
           'call_no', c.call_no,
           'started_at', c.started_at,
           'duration_ms', c.duration_ms,
           'connected', c.connected,
           'stored', t.call_id is not null,
           'parts', cardinality(t.starts),
           'chars', length(t.body),
           'missing_reason', case when t.call_id is not null then null
                                  when c.transcript_id is null then 'no_transcript'
                                  when m.reason is not null then m.reason
                                  else 'not_loaded' end)
           order by c.started_at, c.call_id), '[]'::jsonb),
         count(t.call_id)
    into v_calls, v_stored
    from (select * from private.call cc where cc.lead_id = v_lead
           order by cc.started_at desc, cc.call_id desc limit 500) as c
    left join private.chat_tx_call t
           on v_use and t.call_id = c.call_id and t.lead_id = c.lead_id and t.transcript_id = c.transcript_id
    left join private.chat_tx_miss m
           on m.call_id = c.call_id and m.transcript_id = c.transcript_id and m.retry_after > v_now;

  with st as (
    select t.call_id, c.call_no, c.started_at, t.body, t.starts, t.at_s
      from private.chat_tx_call t
      join private.call c on c.call_id = t.call_id and c.lead_id = t.lead_id and c.transcript_id = t.transcript_id
     where v_use and t.lead_id = v_lead and c.lead_id = v_lead
  ),
  p as (
    select st.call_id, st.call_no, st.started_at, s.n::integer as seq, st.at_s[s.n] as at_s,
           substr(st.body, s.start + 1, coalesce(st.starts[s.n + 1], length(st.body)) - s.start) as text
      from st
     cross join lateral unnest(st.starts) with ordinality as s (start, n)
  ),
  r as (
    select p.*,
           case when v_query is null then 0::real else ts_rank_cd(to_tsvector('english', p.text), v_query) end
             as rank,
           coalesce(p.call_no = any (v_named), false) as named
      from p
  ),
  o as (
    select r.*,
           row_number() over w as ord,
           sum(length(r.text)) over w as run
      from r
    window w as (order by r.named desc, r.rank desc, r.started_at desc, r.call_id, r.seq
                 rows between unbounded preceding and current row)
  )
  select coalesce(jsonb_agg(jsonb_build_object(
           'call_id', o.call_id,
           'call_no', o.call_no,
           'started_at', o.started_at,
           'seq', o.seq,
           'at_s', o.at_s,
           'text', o.text,
           'rank', round(o.rank::numeric, 4))
           order by o.ord), '[]'::jsonb)
    into v_pass
    from o
   where o.run <= v_max;

  return jsonb_build_object('calls', v_calls, 'passages', v_pass, 'stored_calls', v_stored,
                            'total_calls', v_total);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_tx_handoff_want: which calls of an analysis batch the store wants
-- ---------------------------------------------------------------------------
-- p_keys: an array of at most 10 {call_id, transcript_id, masker}. With the flag's handoff off,
-- the cap 0 or the database at the stop line, nothing is wanted. A call is wanted when it exists
-- with that transcript id, its lead is not removed or suppressed, it is not already stored with
-- that transcript id and masker, no live miss holds it back, and it started within recent_days or
-- its lead already has stored calls. No text crosses. Returns {want: [call_id, ...]}.
create function worker.chat_tx_handoff_want(p_keys jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_bad  integer;
  v_conf jsonb;
  v_now  timestamptz;
  v_want jsonb;
begin
  if p_keys is null or jsonb_typeof(p_keys) is distinct from 'array' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_keys';
  end if;
  if jsonb_array_length(p_keys) > 10 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_keys';
  end if;
  select count(*) into v_bad
    from jsonb_array_elements(p_keys) as e (v)
   where jsonb_typeof(e.v) is distinct from 'object'
      or jsonb_typeof(e.v -> 'call_id') is distinct from 'string'
      or jsonb_typeof(e.v -> 'transcript_id') is distinct from 'string'
      or jsonb_typeof(e.v -> 'masker') is distinct from 'string'
      or coalesce((e.v ->> 'masker') !~ '^[a-z0-9._-]{1,20}$', true);
  if v_bad > 0 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_keys';
  end if;

  v_conf := private.chat_tx_conf();
  if not (v_conf ->> 'handoff')::boolean or (v_conf ->> 'cap_bytes')::bigint = 0
     or private.chat_tx_db_bytes() >= (v_conf ->> 'db_stop_bytes')::bigint then
    return jsonb_build_object('want', '[]'::jsonb);
  end if;
  v_now := private.now_ist() at time zone 'Asia/Kolkata';

  select coalesce(jsonb_agg(k.call_id order by k.n), '[]'::jsonb)
    into v_want
    from (select e.v ->> 'call_id' as call_id, e.v ->> 'transcript_id' as transcript_id,
                 e.v ->> 'masker' as masker, e.n
            from jsonb_array_elements(p_keys) with ordinality as e (v, n)) as k
    join private.call c on c.call_id = k.call_id and c.transcript_id = k.transcript_id
    join private.lead l on l.lead_id = c.lead_id
   where l.removed_at is null
     and not exists (select 1 from private.erasure_suppression s where s.lead_id = c.lead_id)
     and not exists (select 1 from private.chat_tx_call t
                      where t.call_id = c.call_id and t.lead_id = c.lead_id and t.transcript_id = c.transcript_id
                        and t.masker = k.masker)
     and not exists (select 1 from private.chat_tx_miss m
                      where m.call_id = c.call_id and m.transcript_id = c.transcript_id and m.retry_after > v_now)
     and (c.started_at >= v_now - make_interval(days => (v_conf ->> 'recent_days')::integer)
          or exists (select 1 from private.chat_tx_call t2 where t2.lead_id = c.lead_id));
  return jsonb_build_object('want', v_want);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_tx_handoff_put: masked calls handed over by the analysis
-- ---------------------------------------------------------------------------
-- p_calls: an array of at most 10 {call_id, transcript_id, body, starts, at_s, turns, masker}. The
-- lead of each call is taken from private.call, never from the worker. Each call passes the checks
-- of worker.chat_tx_put and the want rule of worker.chat_tx_handoff_want again, newest first,
-- under the store's advisory lock. Adds the calls stored to chat_usage.tx_handoff.
-- Returns {stored, refused: {reason: n}, over_cap, db_full}; reasons as for worker.chat_tx_put plus
-- off (the flag's handoff is off), already_stored and not_wanted.
create function worker.chat_tx_handoff_put(p_calls jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_conf    jsonb;
  v_now     timestamptz;
  v_call    jsonb;
  v_lead    text;
  v_reason  text;
  v_res     jsonb;
  v_stored  integer;
  v_over    boolean;
  v_full    boolean;
  v_refused jsonb;
begin
  if p_calls is null or jsonb_typeof(p_calls) is distinct from 'array' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_calls';
  end if;
  if jsonb_array_length(p_calls) > 10 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_calls';
  end if;
  v_conf := private.chat_tx_conf();
  if not (v_conf ->> 'handoff')::boolean then
    return jsonb_build_object('stored', 0,
                              'refused', case when jsonb_array_length(p_calls) > 0
                                              then jsonb_build_object('off', jsonb_array_length(p_calls))
                                              else '{}'::jsonb end,
                              'over_cap', false, 'db_full', false);
  end if;

  perform pg_advisory_xact_lock(hashtext('private.chat_tx_store'));
  v_now := private.now_ist() at time zone 'Asia/Kolkata';
  v_stored := 0;
  v_over := false;
  v_refused := '{}'::jsonb;
  v_full := private.chat_tx_db_bytes() >= (v_conf ->> 'db_stop_bytes')::bigint;

  for v_call in
    select e.v
      from jsonb_array_elements(p_calls) with ordinality as e (v, n)
      left join private.call c on jsonb_typeof(e.v) = 'object' and c.call_id = e.v ->> 'call_id'
     order by c.started_at desc nulls last, e.n
  loop
    v_lead := null;
    if jsonb_typeof(v_call) = 'object' and jsonb_typeof(v_call -> 'call_id') = 'string' then
      select c.lead_id into v_lead from private.call c where c.call_id = v_call ->> 'call_id';
    end if;
    if jsonb_typeof(v_call) is distinct from 'object' then
      v_reason := 'invalid';
    elsif v_lead is null then
      v_reason := 'no_call';
    else
      v_reason := private.chat_tx_check_call(v_lead, v_call);
    end if;
    if v_reason is null and v_full then
      v_reason := 'db_full';
    end if;
    if v_reason is null then
      if exists (select 1 from private.chat_tx_call t
                  where t.call_id = v_call ->> 'call_id' and t.lead_id = v_lead
                    and t.transcript_id = v_call ->> 'transcript_id' and t.masker = v_call ->> 'masker') then
        v_reason := 'already_stored';
      elsif exists (select 1 from private.chat_tx_miss m
                     where m.call_id = v_call ->> 'call_id' and m.transcript_id = v_call ->> 'transcript_id'
                       and m.retry_after > v_now)
            or not exists (select 1 from private.call c
                            where c.call_id = v_call ->> 'call_id'
                              and (c.started_at >= v_now - make_interval(days => (v_conf ->> 'recent_days')::integer)
                                   or exists (select 1 from private.chat_tx_call t2 where t2.lead_id = v_lead))) then
        v_reason := 'not_wanted';
      end if;
    end if;
    if v_reason is null then
      v_res := private.chat_tx_store_call(v_lead, v_call, 'analysis');
      v_reason := nullif(v_res ->> 'result', 'stored');
    end if;
    if v_reason is null then
      v_stored := v_stored + 1;
      continue;
    end if;
    v_refused := jsonb_set(v_refused, array[v_reason],
                           to_jsonb(coalesce((v_refused ->> v_reason)::integer, 0) + 1));
    if v_reason = 'sql_refused' then
      perform private.chat_tx_note_miss(v_call ->> 'call_id', v_call ->> 'transcript_id', 'sql_refused',
                                        'infinity'::timestamptz);
    elsif v_reason in ('over_cap', 'lead_max') then
      v_over := v_over or v_reason = 'over_cap';
      perform private.chat_tx_note_miss(v_call ->> 'call_id', v_call ->> 'transcript_id', 'over_fill_cap',
                                        v_now + interval '1 day');
    elsif v_reason = 'db_full' then
      v_full := true;
    end if;
  end loop;

  if v_stored > 0 then
    insert into private.chat_usage as u (day, tx_handoff) values (private.today_ist(), v_stored)
    on conflict (day) do update set tx_handoff = u.tx_handoff + excluded.tx_handoff;
  end if;
  return jsonb_build_object('stored', v_stored, 'refused', v_refused, 'over_cap', v_over, 'db_full', v_full);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.prune_chat_tx: retention and the trim to the cap (nightly)
-- ---------------------------------------------------------------------------
-- p_masker: the worker's current masking version. Under the store's advisory lock:
--   chat_tx_unasked  calls of leads nobody asked about whose newest stored call started more than
--                    unasked_days ago
--   chat_tx_expired  calls of leads last asked about more than keep_days ago
--   chat_tx_stale    rows whose call moved to another lead, has another transcript or is gone,
--                    whose lead is removed or suppressed, or whose masker is not p_masker
--   chat_tx_miss     miss rows 30 days after retry_after, or whose transcript changed
--   chat_tx_lead     lead rows with no calls, no live lease and no fill claim in the last 2 days
--   chat_tx_evicted  leads evicted when the store is over the cap (down to 90% of it)
-- Returns those counts.
create function worker.prune_chat_tx(p_masker text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_conf    jsonb;
  v_now     timestamptz;
  v_today   date;
  v_unasked bigint;
  v_expired bigint;
  v_stale   bigint;
  v_miss    bigint;
  v_leads   bigint;
  v_total   bigint;
  v_ev      integer;
begin
  if p_masker is null or p_masker !~ '^[a-z0-9._-]{1,20}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_masker';
  end if;
  perform pg_advisory_xact_lock(hashtext('private.chat_tx_store'));
  v_conf := private.chat_tx_conf();
  v_now := private.now_ist() at time zone 'Asia/Kolkata';
  v_today := private.today_ist();

  -- every lead row in line with its calls first (newest_call_at drives the first rule)
  perform private.chat_tx_sync_lead(x.lead_id)
     from (select x0.lead_id from private.chat_tx_lead x0
           union
           select t0.lead_id from private.chat_tx_call t0) as x;

  with gone as (
    delete from private.chat_tx_call t
     using private.chat_tx_lead x
     where x.lead_id = t.lead_id and x.last_used_at is null
       and x.newest_call_at < v_now - make_interval(days => (v_conf ->> 'unasked_days')::integer)
    returning 1
  )
  select count(*) into v_unasked from gone;

  with gone as (
    delete from private.chat_tx_call t
     using private.chat_tx_lead x
     where x.lead_id = t.lead_id
       and x.last_used_at < v_now - make_interval(days => (v_conf ->> 'keep_days')::integer)
    returning 1
  )
  select count(*) into v_expired from gone;

  with gone as (
    delete from private.chat_tx_call t
     where t.masker <> p_masker
        or not exists (select 1 from private.call c
                        where c.call_id = t.call_id and c.lead_id = t.lead_id and c.transcript_id = t.transcript_id)
        or exists (select 1 from private.lead l where l.lead_id = t.lead_id and l.removed_at is not null)
        or exists (select 1 from private.erasure_suppression s where s.lead_id = t.lead_id)
    returning 1
  )
  select count(*) into v_stale from gone;

  with gone as (
    delete from private.chat_tx_miss m
     where m.retry_after < v_now - interval '30 days'
        or not exists (select 1 from private.call c where c.call_id = m.call_id and c.transcript_id = m.transcript_id)
    returning 1
  )
  select count(*) into v_miss from gone;

  perform private.chat_tx_sync_lead(x.lead_id) from private.chat_tx_lead x;

  with gone as (
    delete from private.chat_tx_lead x
     where not exists (select 1 from private.chat_tx_call t where t.lead_id = x.lead_id)
       and (x.fill_until is null or x.fill_until < now())
       and (x.fetched_on is null or x.fetched_on < v_today - 2)
    returning 1
  )
  select count(*) into v_leads from gone;

  v_ev := 0;
  select coalesce(sum(t.bytes), 0) into v_total from private.chat_tx_call t;
  if v_total > (v_conf ->> 'cap_bytes')::bigint then
    v_ev := private.chat_tx_evict(null, 0);
  end if;

  return jsonb_build_object('chat_tx_unasked', v_unasked, 'chat_tx_expired', v_expired, 'chat_tx_stale', v_stale,
                            'chat_tx_miss', v_miss, 'chat_tx_lead', v_leads, 'chat_tx_evicted', v_ev);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_tx_stats: counts for the worker's status row and --check (no id)
-- ---------------------------------------------------------------------------
-- {leads, calls, bytes, cap_mb, cap_bytes, share (of the cap, null when the cap is 0), db_bytes,
--  db_stop_mb, db_full, use, handoff, fill, misses (live), fills_live, today: {fills, fill_failed,
--  bq_bytes, handoff, evicted, answers_used (done answers whose transcripts.used is true)}}
create function worker.chat_tx_stats()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_conf   jsonb;
  v_now    timestamptz;
  v_today  date;
  v_leads  bigint;
  v_calls  bigint;
  v_bytes  bigint;
  v_misses bigint;
  v_live   bigint;
  v_db     bigint;
  v_used   bigint;
  v_u      private.chat_usage%rowtype;
begin
  v_conf := private.chat_tx_conf();
  v_now := private.now_ist() at time zone 'Asia/Kolkata';
  v_today := private.today_ist();
  select count(distinct t.lead_id), count(*), coalesce(sum(t.bytes), 0) into v_leads, v_calls, v_bytes
    from private.chat_tx_call t;
  select count(*) into v_misses from private.chat_tx_miss m where m.retry_after > v_now;
  select count(*) into v_live from private.chat_tx_lead x where x.fill_until > now();
  v_db := private.chat_tx_db_bytes();
  select * into v_u from private.chat_usage u where u.day = v_today;
  select count(*) into v_used
    from private.chat_request r
   where r.state = 'done' and r.asked_at >= (v_today::timestamp at time zone 'Asia/Kolkata')
     and (r.answer #> '{transcripts,used}') = 'true'::jsonb;
  return jsonb_build_object(
    'leads', v_leads,
    'calls', v_calls,
    'bytes', v_bytes,
    'cap_mb', v_conf -> 'cap_mb',
    'cap_bytes', v_conf -> 'cap_bytes',
    'share', case when (v_conf ->> 'cap_bytes')::bigint > 0
                  then round(v_bytes::numeric / (v_conf ->> 'cap_bytes')::bigint, 4) end,
    'db_bytes', v_db,
    'db_stop_mb', v_conf -> 'db_stop_mb',
    'db_full', v_db >= (v_conf ->> 'db_stop_bytes')::bigint,
    'use', v_conf -> 'use',
    'handoff', v_conf -> 'handoff',
    'fill', v_conf -> 'fill',
    'misses', v_misses,
    'fills_live', v_live,
    'today', jsonb_build_object(
      'fills', coalesce(v_u.tx_fills, 0),
      'fill_failed', coalesce(v_u.tx_fill_failed, 0),
      'bq_bytes', coalesce(v_u.tx_bq_bytes, 0),
      'handoff', coalesce(v_u.tx_handoff, 0),
      'evicted', coalesce(v_u.tx_evicted, 0),
      'answers_used', v_used));
end
$$;

-- ---------------------------------------------------------------------------
-- Grants: the new worker functions for hub_worker only; every helper for no role
-- ---------------------------------------------------------------------------

revoke all on function private.chat_tx_int(jsonb, bigint, bigint) from public, anon, authenticated, service_role;
revoke all on function private.chat_tx_conf() from public, anon, authenticated, service_role;
revoke all on function private.chat_tx_db_bytes() from public, anon, authenticated, service_role;
revoke all on function private.chat_recheck(bigint, text) from public, anon, authenticated, service_role;
revoke all on function private.chat_tx_note_miss(text, text, text, timestamptz)
  from public, anon, authenticated, service_role;
revoke all on function private.chat_tx_sync_lead(text) from public, anon, authenticated, service_role;
revoke all on function private.chat_tx_evict(text, bigint) from public, anon, authenticated, service_role;
revoke all on function private.chat_tx_make_room(text, bigint) from public, anon, authenticated, service_role;
revoke all on function private.chat_tx_check_call(text, jsonb) from public, anon, authenticated, service_role;
revoke all on function private.chat_tx_store_call(text, jsonb, text) from public, anon, authenticated, service_role;

revoke all on function worker.chat_tx_plan(bigint, text, jsonb) from public, anon, authenticated, service_role;
revoke all on function worker.chat_tx_put(bigint, text, uuid, jsonb) from public, anon, authenticated, service_role;
revoke all on function worker.chat_tx_fill_done(bigint, text, uuid, jsonb)
  from public, anon, authenticated, service_role;
revoke all on function worker.chat_transcript(bigint, text, jsonb) from public, anon, authenticated, service_role;
revoke all on function worker.chat_tx_handoff_want(jsonb) from public, anon, authenticated, service_role;
revoke all on function worker.chat_tx_handoff_put(jsonb) from public, anon, authenticated, service_role;
revoke all on function worker.prune_chat_tx(text) from public, anon, authenticated, service_role;
revoke all on function worker.chat_tx_stats() from public, anon, authenticated, service_role;
grant execute on function worker.chat_tx_plan(bigint, text, jsonb) to hub_worker;
grant execute on function worker.chat_tx_put(bigint, text, uuid, jsonb) to hub_worker;
grant execute on function worker.chat_tx_fill_done(bigint, text, uuid, jsonb) to hub_worker;
grant execute on function worker.chat_transcript(bigint, text, jsonb) to hub_worker;
grant execute on function worker.chat_tx_handoff_want(jsonb) to hub_worker;
grant execute on function worker.chat_tx_handoff_put(jsonb) to hub_worker;
grant execute on function worker.prune_chat_tx(text) to hub_worker;
grant execute on function worker.chat_tx_stats() to hub_worker;

reset role;
