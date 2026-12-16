-- Load this lead: a person asks for a lead id that shows nothing, and the worker looks the lead up
-- again and stores it with its whole call history, when it is a lead the dashboard once held and
-- the person may open it.
--
-- Access. Every exact id that shows nothing gets the same offer, and every negative ends as the
-- same answer at the same time: an id never held, an erased id, someone else's stored lead and
-- someone else's removed lead all read `queued`, then `loading`, then `not_available`, never before
-- the request's release time (the worker's first claim plus its floor). "Ready" is decided when it
-- is read, by private.in_scope on the stored row, exactly as api.open_lead decides it.
--
-- Nothing typed is kept unless the dashboard holds it: api.lead_load_ask writes the id to the
-- request row and to the access log only when the lead is stored or has a removal record
-- (private.lead_retired) and is not erased (private.erasure_suppression). Otherwise both hold null
-- and the request carries held = false; the worker answers it not_available (reason not_held) with
-- no read. A retried ask (the same client key) returns the request it made without comparing ids,
-- and a second ask for the same id makes a second request, so neither tells whether an id is held.
--
-- Table (RLS on, no policy, no grant, like every private table):
--   private.lead_load_request   one ask: who, the id when held, the client key, the IST day of the
--       ask, the state (queued, running, done, failed, expired), whether the asker may open the
--       lead (in_scope, decided by the worker), the outcome (loaded: this request stored the lead,
--       the retention keep reason `loaded`; stored: it was stored already; not_available), an Ops
--       reason code, the analysis put back (restored, partial, restoring, none), the lease, the
--       attempts and the times. No foreign key to the lead: the lead is usually not stored.
--
-- API (security definer as hub_api, search_path '', first statement private.current_access(),
-- then the rate limit, execute for authenticated only):
--   api.lead_load_status()                              rate lead_load_poll
--   api.lead_load_ask(p_lead_id text, p_client_key uuid)  rate lead_load
--   api.lead_load_poll(p_request_id bigint)             rate lead_load_poll
-- A refusal is an answer (state refused with the status), not an error. Only ids of 7 to 12
-- digits are accepted (private.lead_load_id).
--
-- Worker (security definer as hub_api, search_path '', execute for hub_worker only; every write
-- is fenced on state running and the caller's worker id; never a user id):
--   worker.lead_load_claim(p_worker_id text, p_lease_s integer, p_max_leads integer, p_floor_s integer)
--   worker.lead_load_scope(p_worker_id text, p_lead_id text, p_owner bigint, p_manager bigint)
--   worker.lead_load_extend(p_worker_id text, p_lead_id text, p_lease_s integer)
--   worker.lead_load_mark_loaded(p_worker_id text, p_lead_id text)
--   worker.lead_load_decline(p_worker_id text, p_lead_id text, p_reason text)
--   worker.lead_load_finish(p_worker_id text, p_lead_id text, p_reason text, p_analysis text)
--   worker.lead_load_fail(p_worker_id text, p_lead_id text, p_reason text, p_retry boolean, p_batch boolean)
--   worker.lead_load_reclaim(p_expire_hours integer)
--   worker.lead_load_counts()
--   worker.prune_lead_load(p_keep_days integer)
--
-- Private helpers (revoked from every role): lead_load_id, lead_load_clock, lead_load_status,
-- lead_load_analysis, lead_load_answer, lead_load_erase (the erasure trigger).
--
-- Changes to existing objects: the access-log action lead_load, two rate-limit actions
-- (lead_load 10, lead_load_poll 1200 an hour), the flag lead_load_roles ([]: off for everyone at
-- once), api.admin_access_log accepts lead_load (body otherwise unchanged), private.retention_scan
-- gains the keep reason `loaded` (after `user`: a request whose outcome is loaded keeps the lead
-- until worker.prune_lead_load deletes it), and the trigger lead_load_erased makes the requests
-- of a lead put under erasure like those of an id never held (no id, held false; a running one
-- answered not_available at once), so no keep reason survives and no answer changes.

set role hub_api;

-- ---------------------------------------------------------------------------
-- Table
-- ---------------------------------------------------------------------------

create table private.lead_load_request (
  request_id  bigint generated always as identity primary key,
  user_id     uuid not null,
  -- the asked id, only when the dashboard holds it; null otherwise (nothing typed is kept)
  lead_id     text check (lead_id ~ '^[0-9]{7,12}$'),
  held        boolean not null,
  client_key  uuid not null,
  asked_at    timestamptz not null default now(),
  ask_day     date not null,
  state       text not null default 'queued'
              check (state in ('queued', 'running', 'done', 'failed', 'expired')),
  in_scope    boolean,
  outcome     text check (outcome in ('loaded', 'stored', 'not_available')),
  reason      text check (reason ~ '^[a-z][a-z0-9_]{0,39}$'),
  analysis    text check (analysis in ('restored', 'partial', 'restoring', 'none')),
  worker_id   text check (length(worker_id) between 1 and 100),
  lease_until timestamptz,
  attempts    smallint not null default 0 check (attempts between 0 and 3),
  started_at  timestamptz,
  finished_at timestamptz,
  release_at  timestamptz,
  done_day    date,
  constraint lead_load_request_client_key unique (user_id, client_key),
  constraint lead_load_request_held_id check (held = (lead_id is not null)),
  constraint lead_load_request_running_has_lease check (state <> 'running' or lease_until is not null),
  constraint lead_load_request_open_has_no_end check ((state in ('queued', 'running')) = (finished_at is null)),
  constraint lead_load_request_done_has_outcome check (state <> 'done' or outcome is not null)
);

create index lead_load_request_queued_idx on private.lead_load_request (request_id) where state = 'queued';
create index lead_load_request_lease_idx on private.lead_load_request (lease_until) where state = 'running';
create index lead_load_request_lead_idx on private.lead_load_request (lead_id);
create index lead_load_request_user_day_idx on private.lead_load_request (user_id, ask_day);
create index lead_load_request_done_day_idx on private.lead_load_request (done_day);

comment on table private.lead_load_request is
  'One ask to load a lead again. The lead id only when the dashboard holds it. Reached only through '
  'api.lead_load_* and worker.lead_load_* functions; pruned by worker.prune_lead_load.';

alter table private.lead_load_request enable row level security;
revoke all on private.lead_load_request from public, anon, authenticated, service_role;
revoke all on all sequences in schema private from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- Access-log action, rate limits, flag
-- ---------------------------------------------------------------------------

alter table private.access_log drop constraint access_log_action_check;
alter table private.access_log add constraint access_log_action_check check (action in
  ('list', 'search', 'open_lead', 'lead_activity', 'call_card', 'mark_promise', 'export', 'signin',
   'admin', 'chat_ask', 'chat_answer', 'chat_read', 'chat_clear', 'lead_load'));

alter table private.rate_limit drop constraint rate_limit_action_check;
alter table private.rate_limit add constraint rate_limit_action_check check (action in
  ('list', 'search', 'home', 'open', 'calls', 'mark', 'fresh', 'admin', 'me', 'options', 'persona',
   'chat', 'chat_poll', 'chat_read', 'export', 'lead_load', 'lead_load_poll'));
insert into private.rate_limit (action, per_hour) values ('lead_load', 10), ('lead_load_poll', 1200);

-- lead_load_roles: the roles that may load a lead; [] switches it off for everyone at once.
insert into private.app_flag (name, value) values ('lead_load_roles', '[]'::jsonb);

-- ---------------------------------------------------------------------------
-- private.lead_load_id: the one id shape an ask may name
-- ---------------------------------------------------------------------------
create function private.lead_load_id(p_lead_id text)
returns text
language plpgsql
immutable
set search_path = ''
as $$
begin
  if p_lead_id is null or p_lead_id !~ '^[0-9]{7,12}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'lead_id';
  end if;
  return p_lead_id;
end
$$;

-- ---------------------------------------------------------------------------
-- private.lead_load_clock: the worker's status row, read once
-- ---------------------------------------------------------------------------
-- From sync_state facts / lead_load: on, the working hours (work_start, work_stop; IST, from
-- private.now_ist so clock_override works in tests), whether the worker beat in the last 120
-- seconds, whether the lookup allowance holds no batch today (limit and limit_day), and the caps.
-- The detail's numbers never widen a cap: a missing or out-of-range day_max (0 to 500),
-- user_day_max (1 to 50) or queue_max (1 to 100) falls back to 40, 10 and 50.
create function private.lead_load_clock()
returns jsonb
language plpgsql
stable
set search_path = ''
as $$
declare
  v_detail jsonb;
  v_has    boolean;
  v_now    timestamptz;
  v_today  date;
  v_time   time;
  v_start  time;
  v_stop   time;
  v_beat   timestamptz;
  v_opens  timestamptz;
begin
  v_now := private.now_ist() at time zone 'Asia/Kolkata';
  v_today := private.today_ist();
  v_time := private.now_ist()::time;
  select s.detail into v_detail from private.sync_state s where s.lane = 'facts' and s.source = 'lead_load';
  v_has := found;
  if v_detail is null or jsonb_typeof(v_detail) is distinct from 'object' then
    v_detail := '{}'::jsonb;
  end if;
  v_start := case when (v_detail ->> 'work_start') ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'
                  then (v_detail ->> 'work_start')::time else time '08:00' end;
  v_stop := case when (v_detail ->> 'work_stop') ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'
                 then (v_detail ->> 'work_stop')::time else time '22:00' end;
  if jsonb_typeof(v_detail -> 'beat_at') = 'string' then
    begin
      v_beat := (v_detail ->> 'beat_at')::timestamptz;
    exception when others then
      v_beat := null;
    end;
  end if;
  if not (v_time >= v_start and v_time < v_stop) then
    v_opens := (case when v_time < v_start then v_today else v_today + 1 end + v_start) at time zone 'Asia/Kolkata';
  end if;
  return jsonb_build_object(
    'on', v_has and coalesce((v_detail -> 'on') = 'true'::jsonb, false),
    'hours', v_time >= v_start and v_time < v_stop,
    'opens_at', v_opens,
    'tomorrow', ((v_today + 1) + v_start) at time zone 'Asia/Kolkata',
    'beating', v_beat is not null and v_beat >= v_now - interval '120 seconds',
    'limit', coalesce((v_detail -> 'limit') = 'true'::jsonb, false)
             and coalesce(v_detail ->> 'limit_day' = to_char(v_today, 'YYYY-MM-DD'), false),
    'day_max', case
      when jsonb_typeof(v_detail -> 'day_max') = 'number' and (v_detail ->> 'day_max') ~ '^[0-9]{1,6}$'
           and (v_detail ->> 'day_max')::integer <= 500 then (v_detail ->> 'day_max')::integer
      else 40 end,
    'user_day_max', case
      when jsonb_typeof(v_detail -> 'user_day_max') = 'number' and (v_detail ->> 'user_day_max') ~ '^[0-9]{1,6}$'
           and (v_detail ->> 'user_day_max')::integer between 1 and 50 then (v_detail ->> 'user_day_max')::integer
      else 10 end,
    'queue_max', case
      when jsonb_typeof(v_detail -> 'queue_max') = 'number' and (v_detail ->> 'queue_max') ~ '^[0-9]{1,6}$'
           and (v_detail ->> 'queue_max')::integer between 1 and 100 then (v_detail ->> 'queue_max')::integer
      else 50 end);
end
$$;

-- ---------------------------------------------------------------------------
-- private.lead_load_status: may this person ask now, and if not, why
-- ---------------------------------------------------------------------------
-- {available, reason, opens_at}. First match wins:
--   role          lead_load_roles missing, not an array, or without the caller's role
--   off           no status row, or detail.on is not true
--   limit         the lookup allowance holds no batch today, or day_max leads were loaded today;
--                 opens_at = tomorrow's work_start
--   user_day_cap  the caller asked user_day_max times today; opens_at = tomorrow's work_start
--   busy          queue_max requests are open
--   hours         outside working hours: accepted, loads after opens_at
--   worker_down   the worker has not beaten for 120 seconds: accepted
-- None of it depends on any lead id.
create function private.lead_load_status(v private.access_ctx)
returns jsonb
language plpgsql
stable
set search_path = ''
as $$
declare
  v_roles  jsonb;
  c        jsonb;
  v_today  date;
  v_loaded bigint;
  v_asked  bigint;
  v_open   bigint;
  v_reason text;
  v_opens  timestamptz;
begin
  v_today := private.today_ist();
  select f.value into v_roles from private.app_flag f where f.name = 'lead_load_roles';
  c := private.lead_load_clock();
  select count(*) into v_loaded from private.lead_load_request r
   where r.outcome = 'loaded' and r.done_day = v_today;
  select count(*) into v_asked from private.lead_load_request r
   where r.user_id = v.user_id and r.ask_day = v_today;
  select count(*) into v_open from private.lead_load_request r where r.state in ('queued', 'running');

  if v_roles is null or jsonb_typeof(v_roles) is distinct from 'array' or v.app_role is null
     or not (v_roles ? v.app_role) then
    v_reason := 'role';
  elsif not (c ->> 'on')::boolean then
    v_reason := 'off';
  elsif (c ->> 'limit')::boolean or v_loaded >= (c ->> 'day_max')::integer then
    v_reason := 'limit';
    v_opens := (c ->> 'tomorrow')::timestamptz;
  elsif v_asked >= (c ->> 'user_day_max')::integer then
    v_reason := 'user_day_cap';
    v_opens := (c ->> 'tomorrow')::timestamptz;
  elsif v_open >= (c ->> 'queue_max')::integer then
    v_reason := 'busy';
  elsif not (c ->> 'hours')::boolean then
    v_reason := 'hours';
    v_opens := (c ->> 'opens_at')::timestamptz;
  elsif not (c ->> 'beating')::boolean then
    v_reason := 'worker_down';
  end if;

  return jsonb_build_object(
    'available', v_reason is null or v_reason in ('hours', 'worker_down'),
    'reason', v_reason,
    'opens_at', v_opens);
end
$$;

-- ---------------------------------------------------------------------------
-- private.lead_load_analysis: the analysis line of a ready answer
-- ---------------------------------------------------------------------------
-- What the request recorded, checked again against the lead's removal record now: a restore still
-- pending (or failed, which an operator retries) is restoring, a partial one partial; with no
-- record left a restore the request waited for has finished (restored).
create function private.lead_load_analysis(p_lead_id text, p_analysis text)
returns text
language plpgsql
stable
set search_path = ''
as $$
declare
  v_state text;
begin
  select t.restore_state into v_state from private.lead_retired t where t.lead_id = p_lead_id;
  if not found then
    return case when p_analysis = 'restoring' then 'restored' else p_analysis end;
  end if;
  return case when v_state = 'partial' then 'partial'
              when v_state in ('pending', 'failed') then 'restoring'
              else p_analysis end;
end
$$;

-- ---------------------------------------------------------------------------
-- private.lead_load_answer: one request as its asker sees it
-- ---------------------------------------------------------------------------
-- ready (with analysis) when the lead is stored and the caller may open it now, whatever the
-- request's state (while the worker is still putting its saved analysis back: as running).
-- Otherwise, never the request's lead, reason or scope:
--   queued    limit (opens_at tomorrow) while the lookup allowance or the day's loads are spent;
--             asleep (opens_at) outside working hours; paused while the worker is off or not
--             beating; else as running
--   running   slow from 3 minutes after the ask, else loading
--   final     as running until release_at; then expired, failed (a failure the asker was not
--             found out of scope for), or not_available
create function private.lead_load_answer(r private.lead_load_request, v private.access_ctx)
returns jsonb
language plpgsql
stable
set search_path = ''
as $$
declare
  v_lead private.lead%rowtype;
  c      jsonb;
  v_wait text;
begin
  v_wait := case when now() - (r).asked_at >= interval '3 minutes' then 'slow' else 'loading' end;
  if (r).lead_id is not null then
    select * into v_lead from private.lead l where l.lead_id = (r).lead_id;
    if found and private.in_scope(v_lead, v) then
      -- stored a moment ago, its saved analysis still being read: the worker finishes in seconds
      if (r).state = 'running' and exists (select 1 from private.lead_retired t
           where t.lead_id = (r).lead_id and t.restore_state = 'pending') then
        return jsonb_build_object('state', v_wait);
      end if;
      return jsonb_build_object('state', 'ready', 'analysis', private.lead_load_analysis((r).lead_id, (r).analysis));
    end if;
  end if;

  if (r).state = 'queued' then
    c := private.lead_load_clock();
    if (c ->> 'limit')::boolean
       or (select count(*) from private.lead_load_request q
            where q.outcome = 'loaded' and q.done_day = private.today_ist()) >= (c ->> 'day_max')::integer then
      return jsonb_build_object('state', 'limit', 'opens_at', c -> 'tomorrow');
    elsif not (c ->> 'hours')::boolean then
      return jsonb_build_object('state', 'asleep', 'opens_at', c -> 'opens_at');
    elsif not ((c ->> 'on')::boolean and (c ->> 'beating')::boolean) then
      return jsonb_build_object('state', 'paused');
    end if;
    return jsonb_build_object('state', v_wait);
  elsif (r).state = 'running' then
    return jsonb_build_object('state', v_wait);
  elsif (r).release_at is not null and now() < (r).release_at then
    return jsonb_build_object('state', v_wait);
  elsif (r).state = 'expired' then
    return jsonb_build_object('state', 'expired');
  elsif (r).state = 'failed' and (r).in_scope is distinct from false then
    return jsonb_build_object('state', 'failed');
  end if;
  return jsonb_build_object('state', 'not_available');
end
$$;

-- ---------------------------------------------------------------------------
-- api.lead_load_status
-- ---------------------------------------------------------------------------
-- The status alone ({available, reason, opens_at}); the app asks it only where it would offer the
-- load, and hides the offer for role and off. Not logged.
create function api.lead_load_status()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v private.access_ctx;
begin
  v := private.current_access();
  perform private.rate_check(v, 'lead_load_poll');
  return private.lead_load_status(v);
end
$$;

-- ---------------------------------------------------------------------------
-- api.lead_load_ask
-- ---------------------------------------------------------------------------
-- Writes refused while writes are paused. p_lead_id: 7 to 12 digits (else invalid_argument, nothing
-- stored or logged); p_client_key required. In order:
--   the same client key: {request_id, state: queued, status} of the request it made;
--   status role or off: {request_id: null, state: refused, status};
--   the lead is stored, held and the caller may open it: {request_id: null, state: ready, status};
--   under one advisory lock, a status that is not available (limit, user_day_cap, busy):
--   {request_id: null, state: refused, status};
--   else a request is queued: {request_id, state: queued, status}.
-- Every answer but ready is the same for any id. Logged as lead_load with {request_id}, {ready:
-- true} or {refused: reason}; the lead id in the log and the request only when held.
create function api.lead_load_ask(p_lead_id text, p_client_key uuid)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_lead   private.lead%rowtype;
  v_id     bigint;
  v_held   boolean;
  v_status jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'lead_load');
  perform private.require_writable();
  perform private.lead_load_id(p_lead_id);
  if p_client_key is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'client_key';
  end if;

  -- a retried ask returns the request it made; the ids are not compared, so a retry never tells
  -- whether an id is held
  select r.request_id into v_id from private.lead_load_request r
   where r.user_id = v.user_id and r.client_key = p_client_key;
  if found then
    return jsonb_build_object('request_id', v_id, 'state', 'queued', 'status', private.lead_load_status(v));
  end if;

  -- held: stored, or removed with a record, and not erased
  v_held := not exists (select 1 from private.erasure_suppression s where s.lead_id = p_lead_id)
            and (exists (select 1 from private.lead l where l.lead_id = p_lead_id)
                 or exists (select 1 from private.lead_retired t where t.lead_id = p_lead_id));

  v_status := private.lead_load_status(v);
  if v_status ->> 'reason' in ('role', 'off') then
    perform private.log_access(v, 'lead_load', case when v_held then p_lead_id end,
      jsonb_build_object('refused', v_status ->> 'reason'), 0);
    return jsonb_build_object('request_id', null, 'state', 'refused', 'status', v_status);
  end if;

  if v_held then
    select * into v_lead from private.lead l where l.lead_id = p_lead_id;
    if found and private.in_scope(v_lead, v) then
      perform private.log_access(v, 'lead_load', p_lead_id, jsonb_build_object('ready', true), 1);
      return jsonb_build_object('request_id', null, 'state', 'ready', 'status', v_status);
    end if;
  end if;

  -- one ask at a time across all users until commit, so the caps cannot be overshot
  perform pg_catalog.pg_advisory_xact_lock(7310245188034);
  v_status := private.lead_load_status(v);
  if not (v_status ->> 'available')::boolean then
    perform private.log_access(v, 'lead_load', case when v_held then p_lead_id end,
      jsonb_build_object('refused', v_status ->> 'reason'), 0);
    return jsonb_build_object('request_id', null, 'state', 'refused', 'status', v_status);
  end if;

  begin
    insert into private.lead_load_request (user_id, lead_id, held, client_key, ask_day)
    values (v.user_id, case when v_held then p_lead_id end, v_held, p_client_key, private.today_ist())
    returning request_id into v_id;
  exception when unique_violation then
    -- the same ask, committed by a parallel call a moment ago
    select r.request_id into v_id from private.lead_load_request r
     where r.user_id = v.user_id and r.client_key = p_client_key;
    return jsonb_build_object('request_id', v_id, 'state', 'queued', 'status', private.lead_load_status(v));
  end;

  perform private.log_access(v, 'lead_load', case when v_held then p_lead_id end,
    jsonb_build_object('request_id', v_id), 1);
  return jsonb_build_object('request_id', v_id, 'state', 'queued', 'status', private.lead_load_status(v));
end
$$;

-- ---------------------------------------------------------------------------
-- api.lead_load_poll
-- ---------------------------------------------------------------------------
-- The caller's own request only (not_found otherwise), as private.lead_load_answer gives it. Not
-- logged; opening the loaded lead logs open_lead as always.
create function api.lead_load_poll(p_request_id bigint)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v     private.access_ctx;
  v_row private.lead_load_request%rowtype;
begin
  v := private.current_access();
  perform private.rate_check(v, 'lead_load_poll');
  if p_request_id is null or p_request_id < 1 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'request_id';
  end if;
  select * into v_row from private.lead_load_request r
   where r.request_id = p_request_id and r.user_id = v.user_id;
  if not found then
    raise exception 'not_found' using errcode = 'P0002';
  end if;
  return private.lead_load_answer(v_row, v);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.lead_load_claim
-- ---------------------------------------------------------------------------
-- Marks running (for update skip locked) every queued request of the oldest p_max_leads held lead
-- ids, and every queued request whose id is not held, with this worker id, a lease of p_lease_s,
-- attempts + 1, the first start and release_at = the first start + p_floor_s. Returns one row per
-- lead id claimed (null: the requests whose id is not held) with how many requests, and whether the
-- lead is under erasure, stored, or has a removal record now. Never a user id. p_worker_id 1 to 100
-- characters, p_lease_s 60 to 1800, p_max_leads 1 to 50, p_floor_s 30 to 300.
create function worker.lead_load_claim(p_worker_id text, p_lease_s integer, p_max_leads integer, p_floor_s integer)
returns table (lead_id text, requests integer, erased boolean, stored boolean, retired boolean)
language plpgsql
volatile
security definer
set search_path = ''
as $$
#variable_conflict use_column
declare
  v_ids     text[];
  v_claimed bigint[];
begin
  if p_worker_id is null or length(p_worker_id) not between 1 and 100 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_worker_id';
  end if;
  if p_lease_s is null or p_lease_s not between 60 and 1800 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_lease_s';
  end if;
  if p_max_leads is null or p_max_leads not between 1 and 50 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_max_leads';
  end if;
  if p_floor_s is null or p_floor_s not between 30 and 300 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_floor_s';
  end if;

  v_ids := array(select q.lead_id from private.lead_load_request q
                  where q.state = 'queued' and q.lead_id is not null
                  group by q.lead_id
                  order by min(q.request_id)
                  limit p_max_leads);

  with picked as (
    select q.request_id from private.lead_load_request q
     where q.state = 'queued' and (q.lead_id is null or q.lead_id = any(v_ids))
       for update skip locked
  ),
  claimed as (
    update private.lead_load_request r
       set state = 'running', worker_id = p_worker_id,
           lease_until = now() + make_interval(secs => p_lease_s),
           attempts = r.attempts + 1,
           started_at = coalesce(r.started_at, now()),
           release_at = coalesce(r.release_at, now() + make_interval(secs => p_floor_s))
      from picked p
     where r.request_id = p.request_id
    returning r.request_id
  )
  select coalesce(array_agg(c.request_id), '{}') into v_claimed from claimed c;

  return query
    select g.lead_id,
           g.n::integer,
           g.lead_id is not null and exists (select 1 from private.erasure_suppression s where s.lead_id = g.lead_id),
           g.lead_id is not null and exists (select 1 from private.lead l where l.lead_id = g.lead_id),
           g.lead_id is not null and exists (select 1 from private.lead_retired t where t.lead_id = g.lead_id)
      from (select x.lead_id, count(*) as n
              from private.lead_load_request x
             where x.request_id = any(v_claimed)
             group by x.lead_id) as g
     order by g.lead_id nulls last;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.lead_load_scope
-- ---------------------------------------------------------------------------
-- For each of this worker's running requests of the lead: may the asker open it? The lead as the
-- API would judge it: the stored row when there is one, else a row holding only the owner and the
-- manager the worker worked out from the source (removed_at null). Each asker is resolved again
-- (private.chat_access: a disabled, inactive or unknown account is role none and never in scope)
-- and judged by private.in_scope itself. Sets in_scope; returns how many are in scope, never who.
create function worker.lead_load_scope(p_worker_id text, p_lead_id text, p_owner bigint, p_manager bigint)
returns integer
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_lead private.lead%rowtype;
  v_n    integer;
begin
  if p_worker_id is null or p_lead_id is null or p_lead_id !~ '^[0-9]{7,12}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_lead_id';
  end if;
  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found then
    v_lead.lead_id := p_lead_id;
    v_lead.owner_person_id := p_owner;
    v_lead.manager_person_id := p_manager;
    v_lead.removed_at := null;
  end if;
  update private.lead_load_request r
     set in_scope = coalesce((private.chat_access(r.user_id)).app_role <> 'none'
                             and private.in_scope(v_lead, private.chat_access(r.user_id)), false)
   where r.lead_id = p_lead_id and r.state = 'running' and r.worker_id = p_worker_id;
  select count(*) into v_n from private.lead_load_request r
   where r.lead_id = p_lead_id and r.state = 'running' and r.worker_id = p_worker_id and r.in_scope;
  return v_n;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.lead_load_extend
-- ---------------------------------------------------------------------------
-- Renews the lease of this worker's running requests of the lead (p_lead_id null: all of them) to
-- p_lease_s (60 to 1800) from now. Returns how many: 0 means a reclaim took them back, and the
-- worker leaves that lead (or the whole claim) alone.
create function worker.lead_load_extend(p_worker_id text, p_lead_id text, p_lease_s integer)
returns integer
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n integer;
begin
  if p_worker_id is null or p_lease_s is null or p_lease_s not between 60 and 1800 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_worker_id, p_lease_s';
  end if;
  update private.lead_load_request r
     set lease_until = now() + make_interval(secs => p_lease_s)
   where r.state = 'running' and r.worker_id = p_worker_id and (p_lead_id is null or r.lead_id = p_lead_id);
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.lead_load_decline
-- ---------------------------------------------------------------------------
-- This worker's running requests of the lead whose asker may not open it (in_scope false) become
-- done, not_available with p_reason, before the lead is stored for the others, so they are answered
-- with the other answers that need no store. Returns how many.
create function worker.lead_load_decline(p_worker_id text, p_lead_id text, p_reason text)
returns integer
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n integer;
begin
  if p_worker_id is null or p_lead_id is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_lead_id';
  end if;
  if p_reason is null or p_reason !~ '^[a-z][a-z0-9_]{0,39}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_reason';
  end if;
  update private.lead_load_request r
     set state = 'done', finished_at = now(), done_day = private.today_ist(),
         outcome = 'not_available', reason = p_reason
   where r.lead_id = p_lead_id and r.state = 'running' and r.worker_id = p_worker_id
     and r.in_scope is false and r.outcome is null;
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.lead_load_mark_loaded
-- ---------------------------------------------------------------------------
-- Called inside the write transaction that stores the lead: the in-scope requests get outcome
-- loaded (the keep reason), committed with the lead row. Returns how many.
create function worker.lead_load_mark_loaded(p_worker_id text, p_lead_id text)
returns integer
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n integer;
begin
  if p_worker_id is null or p_lead_id is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_lead_id';
  end if;
  update private.lead_load_request r
     set outcome = 'loaded', done_day = coalesce(r.done_day, private.today_ist())
   where r.lead_id = p_lead_id and r.state = 'running' and r.worker_id = p_worker_id and r.in_scope
     and exists (select 1 from private.lead l where l.lead_id = p_lead_id);
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.lead_load_finish
-- ---------------------------------------------------------------------------
-- This worker's running requests of the lead (p_lead_id null: those whose id is not held) become
-- done. Outcome where none was set: stored when the lead is stored and the asker in scope, else
-- not_available with p_reason (an Ops code). p_analysis (restored, partial, restoring, none) for the
-- in-scope askers. Returns how many.
create function worker.lead_load_finish(p_worker_id text, p_lead_id text, p_reason text, p_analysis text)
returns integer
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n integer;
begin
  if p_worker_id is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_worker_id';
  end if;
  if p_reason is not null and p_reason !~ '^[a-z][a-z0-9_]{0,39}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_reason';
  end if;
  if p_analysis is not null and p_analysis not in ('restored', 'partial', 'restoring', 'none') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_analysis';
  end if;
  update private.lead_load_request r
     set state = 'done', finished_at = now(), done_day = private.today_ist(),
         outcome = coalesce(r.outcome, case
           when r.in_scope and exists (select 1 from private.lead l where l.lead_id = r.lead_id) then 'stored'
           else 'not_available' end),
         reason = case
           when r.outcome is null
                and not (coalesce(r.in_scope, false)
                         and exists (select 1 from private.lead l where l.lead_id = r.lead_id))
           then p_reason end,
         analysis = case when r.in_scope then p_analysis end
   where r.state = 'running' and r.worker_id = p_worker_id and r.lead_id is not distinct from p_lead_id;
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.lead_load_fail
-- ---------------------------------------------------------------------------
-- This worker's running requests of the lead (null: those not held). p_retry with fewer than 2
-- attempts: queued again, scope forgotten. Else failed with p_reason. p_batch (a read of the whole
-- claim failed): the scope is forgotten too, so every asker of the claim reads failed alike; a
-- failure of one lead after the access decision keeps it, so an asker out of scope reads
-- not_available. An outcome already set (loaded) stays. Returns how many.
create function worker.lead_load_fail(
  p_worker_id text, p_lead_id text, p_reason text, p_retry boolean, p_batch boolean)
returns integer
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n integer;
begin
  if p_worker_id is null or p_retry is null or p_batch is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_worker_id, p_retry, p_batch';
  end if;
  if p_reason is null or p_reason !~ '^[a-z][a-z0-9_]{0,39}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_reason';
  end if;
  update private.lead_load_request r
     set state = case when p_retry and r.attempts < 2 then 'queued' else 'failed' end,
         worker_id = case when p_retry and r.attempts < 2 then null else r.worker_id end,
         lease_until = case when p_retry and r.attempts < 2 then null else r.lease_until end,
         in_scope = case when p_batch or (p_retry and r.attempts < 2) then null else r.in_scope end,
         finished_at = case when p_retry and r.attempts < 2 then null else now() end,
         done_day = case when p_retry and r.attempts < 2 then r.done_day else private.today_ist() end,
         reason = case when p_retry and r.attempts < 2 then r.reason else p_reason end
   where r.state = 'running' and r.worker_id = p_worker_id and r.lead_id is not distinct from p_lead_id;
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.lead_load_reclaim
-- ---------------------------------------------------------------------------
-- Running requests whose lease passed: queued again (scope forgotten) while they have had fewer
-- than 2 attempts, else failed (worker_lost, scope forgotten). Queued requests asked more than
-- p_expire_hours (1 to 48) ago: expired. Returns {requeued, failed, expired}.
create function worker.lead_load_reclaim(p_expire_hours integer)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_requeued bigint;
  v_failed   bigint;
  v_expired  bigint;
begin
  if p_expire_hours is null or p_expire_hours not between 1 and 48 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_expire_hours';
  end if;
  with lost as (
    update private.lead_load_request r
       set state = case when r.attempts < 2 then 'queued' else 'failed' end,
           worker_id = case when r.attempts < 2 then null else r.worker_id end,
           lease_until = case when r.attempts < 2 then null else r.lease_until end,
           in_scope = null,
           finished_at = case when r.attempts < 2 then null else now() end,
           done_day = case when r.attempts < 2 then r.done_day else private.today_ist() end,
           reason = case when r.attempts < 2 then r.reason else 'worker_lost' end
     where r.state = 'running' and r.lease_until < now()
    returning r.state
  )
  select count(*) filter (where l.state = 'queued'), count(*) filter (where l.state = 'failed')
    into v_requeued, v_failed
    from lost l;

  update private.lead_load_request r
     set state = 'expired', finished_at = now(), done_day = private.today_ist(), reason = 'expired'
   where r.state = 'queued' and r.asked_at < now() - make_interval(hours => p_expire_hours);
  get diagnostics v_expired = row_count;

  return jsonb_build_object('requeued', v_requeued, 'failed', v_failed, 'expired', v_expired);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.lead_load_counts
-- ---------------------------------------------------------------------------
-- For Ops and /healthz, counts only: today's (IST) asks, loaded, stored, not available (and by
-- reason), failed and expired; the requests queued and running, the oldest queued one's age in
-- seconds, and the most not_available answers one person got today (never who).
create function worker.lead_load_counts()
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v_today date;
  v_out   jsonb;
begin
  v_today := private.today_ist();
  select jsonb_build_object(
           'asks', count(*) filter (where r.ask_day = v_today),
           'loaded', count(*) filter (where r.outcome = 'loaded' and r.done_day = v_today),
           'stored', count(*) filter (where r.outcome = 'stored' and r.done_day = v_today),
           'not_available', count(*) filter (where r.outcome = 'not_available' and r.done_day = v_today),
           'failed', count(*) filter (where r.state = 'failed' and r.done_day = v_today),
           'expired', count(*) filter (where r.state = 'expired' and r.done_day = v_today),
           'queued', count(*) filter (where r.state = 'queued'),
           'running', count(*) filter (where r.state = 'running'),
           'oldest_queued_s', coalesce(round(extract(epoch from now() - min(r.asked_at) filter (where r.state = 'queued'))), 0))
    into v_out
    from private.lead_load_request r;
  return v_out || jsonb_build_object(
    'not_available_by_reason', (
      select coalesce(jsonb_object_agg(x.reason, x.n), '{}'::jsonb)
        from (select r.reason, count(*) as n from private.lead_load_request r
               where r.outcome = 'not_available' and r.done_day = v_today and r.reason is not null
               group by r.reason) as x),
    'probe_max', (
      select coalesce(max(x.n), 0)
        from (select count(*) as n from private.lead_load_request r
               where r.outcome = 'not_available' and r.done_day = v_today
               group by r.user_id) as x));
end
$$;

-- ---------------------------------------------------------------------------
-- worker.prune_lead_load
-- ---------------------------------------------------------------------------
-- Deletes final requests (done, failed, expired) that finished more than p_keep_days (1 to 31) ago.
-- This ends a loaded lead's grace: with its request gone the nightly step may remove it again.
create function worker.prune_lead_load(p_keep_days integer)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n bigint;
begin
  if p_keep_days is null or p_keep_days not between 1 and 31 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_keep_days';
  end if;
  delete from private.lead_load_request r
   where r.state in ('done', 'failed', 'expired')
     and r.finished_at < now() - make_interval(days => p_keep_days);
  get diagnostics v_n = row_count;
  return jsonb_build_object('lead_load_request', v_n);
end
$$;

-- ---------------------------------------------------------------------------
-- The erasure trigger: a lead put under erasure keeps no id in its requests
-- ---------------------------------------------------------------------------
-- Each request of the lead becomes one of an id never held: no id, held false, no scope or
-- analysis, so the keep reason `loaded` ends. A queued one is then claimed as not held; a running
-- one is answered at once (done, not_available, not_held), keeping its release time, as a not-held
-- request of the same claim is; a final one keeps its state, a loaded one reads not_available. The
-- rows stay, so the asker's day count does not change.
create function private.lead_load_erase()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  update private.lead_load_request r
     set lead_id = null, held = false, in_scope = null, analysis = null,
         state = case when r.state = 'running' then 'done' else r.state end,
         outcome = case when r.state = 'running' or r.outcome = 'loaded' then 'not_available' else r.outcome end,
         reason = case when r.state = 'running' then 'not_held' else r.reason end,
         finished_at = case when r.state = 'running' then now() else r.finished_at end,
         done_day = case when r.state = 'running' then private.today_ist() else r.done_day end
   where r.lead_id = new.lead_id;
  return null;
end
$$;

create trigger lead_load_erased
  after insert on private.erasure_suppression
  for each row execute function private.lead_load_erase();

-- ---------------------------------------------------------------------------
-- private.retention_scan: the keep reason `loaded` added (after `user`)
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
  loaded as (
    select distinct x.lead_id
      from private.lead_load_request x join ids on ids.lead_id = x.lead_id
     where x.outcome = 'loaded'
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
           when ld.lead_id is not null then 'loaded'
           when j.lead_id is not null then 'job'
           when t.lead_id is not null then 'open_transcript'
           when a.lead_id is not null then 'audit'
         end
    from ids
    join private.lead l on l.lead_id = ids.lead_id
    left join last_call lc on lc.lead_id = l.lead_id
    left join entered u on u.lead_id = l.lead_id
    left join loaded ld on ld.lead_id = l.lead_id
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
-- api.admin_access_log, recreated: the body of 20261213002000 with lead_load accepted
-- ---------------------------------------------------------------------------
create or replace function api.admin_access_log(
  p_email text default null,
  p_from date default null,
  p_to date default null,
  p_action text default null,
  p_cursor text default null,
  p_size integer default 50)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_email  text;
  v_from   timestamptz;
  v_to     timestamptz;
  v_size   integer;
  v_cursor jsonb;
  v_t      timestamptz;
  v_i      bigint;
  v_rows   jsonb;
  v_count  integer;
  v_last   jsonb;
  v_more   boolean;
  v_next   text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'admin');
  perform private.require_role(v, array['admin', 'leadership']);

  v_email := lower(btrim(p_email));
  if p_email is not null and (v_email = '' or length(v_email) > 254) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'email';
  end if;
  if (p_from is not null and (p_from < date '2020-01-01' or p_from > date '2040-12-31'))
     or (p_to is not null and (p_to < date '2020-01-01' or p_to > date '2040-12-31'))
     or (p_from is not null and p_to is not null and p_from > p_to) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'dates';
  end if;
  if p_action is not null and p_action not in
     ('list', 'search', 'open_lead', 'lead_activity', 'call_card', 'mark_promise', 'export', 'signin', 'admin',
      'chat_ask', 'chat_answer', 'chat_read', 'chat_clear', 'lead_load') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'action';
  end if;
  if p_size is not null and p_size < 1 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'size';
  end if;
  v_size := least(coalesce(p_size, 50), 100);

  v_cursor := private.decode_cursor(p_cursor, 'access_log');
  if v_cursor is not null then
    if jsonb_typeof(v_cursor -> 't') is distinct from 'string' or jsonb_typeof(v_cursor -> 'i') is distinct from 'number'
       or (v_cursor ->> 'i') !~ '^[0-9]{1,18}$' then
      raise exception 'invalid_cursor' using errcode = '22023';
    end if;
    begin
      v_t := (v_cursor ->> 't')::timestamptz;
    exception when others then
      raise exception 'invalid_cursor' using errcode = '22023';
    end;
    v_i := (v_cursor ->> 'i')::bigint;
  end if;

  v_from := p_from::timestamp at time zone 'Asia/Kolkata';
  v_to := (p_to + 1)::timestamp at time zone 'Asia/Kolkata';

  select
    coalesce(jsonb_agg(x.j order by x.rn) filter (where x.rn <= v_size), '[]'::jsonb),
    count(*) filter (where x.rn <= v_size),
    (array_agg(x.k order by x.rn desc) filter (where x.rn <= v_size))[1],
    coalesce(bool_or(x.rn > v_size), false)
  into v_rows, v_count, v_last, v_more
  from (
    select
      row_number() over (order by a.at desc, a.id desc) as rn,
      jsonb_build_object('kind', 'access_log', 't', a.at, 'i', a.id) as k,
      jsonb_build_object(
        'id', a.id,
        'at', a.at,
        'user_id', a.user_id,
        'email', u.email,
        'name', pe.name,
        'app_role', a.app_role,
        'action', a.action,
        'lead_id', a.lead_id,
        'filters', a.filters,
        'rows_returned', a.rows_returned) as j
    from (
      select al.*
      from private.access_log al
      where (p_email is null
             or al.user_id in (select au.user_id from private.app_user au where au.email = v_email))
        and (v_from is null or al.at >= v_from)
        and (v_to is null or al.at < v_to)
        and (p_action is null or al.action = p_action)
        and (v_cursor is null or (al.at, al.id) < (v_t, v_i))
      order by al.at desc, al.id desc
      limit v_size + 1
    ) as a
    left join private.app_user u on u.user_id = a.user_id
    left join private.person pe on pe.person_id = u.person_id
  ) as x;

  if v_more then
    v_next := private.encode_cursor(v_last);
  end if;

  perform private.log_access(v, 'admin', null,
    jsonb_build_object('fn', 'admin_access_log', 'email', v_email, 'from', p_from, 'to', p_to,
                       'action', p_action, 'page', p_cursor is not null), v_count);
  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next);
end
$$;

-- ---------------------------------------------------------------------------
-- Grants
-- ---------------------------------------------------------------------------

revoke all on function private.lead_load_id(text) from public, anon, authenticated, service_role;
revoke all on function private.lead_load_clock() from public, anon, authenticated, service_role;
revoke all on function private.lead_load_status(private.access_ctx) from public, anon, authenticated, service_role;
revoke all on function private.lead_load_analysis(text, text) from public, anon, authenticated, service_role;
revoke all on function private.lead_load_answer(private.lead_load_request, private.access_ctx)
  from public, anon, authenticated, service_role;
revoke all on function private.lead_load_erase() from public, anon, authenticated, service_role;
revoke all on function private.retention_scan(text[], date, integer, integer, integer, boolean)
  from public, anon, authenticated, service_role;

revoke all on function api.lead_load_status() from public, anon, authenticated, service_role;
revoke all on function api.lead_load_ask(text, uuid) from public, anon, authenticated, service_role;
revoke all on function api.lead_load_poll(bigint) from public, anon, authenticated, service_role;
grant execute on function api.lead_load_status() to authenticated;
grant execute on function api.lead_load_ask(text, uuid) to authenticated;
grant execute on function api.lead_load_poll(bigint) to authenticated;

revoke all on function worker.lead_load_claim(text, integer, integer, integer) from public, anon, authenticated, service_role;
revoke all on function worker.lead_load_scope(text, text, bigint, bigint) from public, anon, authenticated, service_role;
revoke all on function worker.lead_load_extend(text, text, integer) from public, anon, authenticated, service_role;
revoke all on function worker.lead_load_decline(text, text, text) from public, anon, authenticated, service_role;
revoke all on function worker.lead_load_mark_loaded(text, text) from public, anon, authenticated, service_role;
revoke all on function worker.lead_load_finish(text, text, text, text) from public, anon, authenticated, service_role;
revoke all on function worker.lead_load_fail(text, text, text, boolean, boolean)
  from public, anon, authenticated, service_role;
revoke all on function worker.lead_load_reclaim(integer) from public, anon, authenticated, service_role;
revoke all on function worker.lead_load_counts() from public, anon, authenticated, service_role;
revoke all on function worker.prune_lead_load(integer) from public, anon, authenticated, service_role;
grant execute on function worker.lead_load_claim(text, integer, integer, integer) to hub_worker;
grant execute on function worker.lead_load_scope(text, text, bigint, bigint) to hub_worker;
grant execute on function worker.lead_load_extend(text, text, integer) to hub_worker;
grant execute on function worker.lead_load_decline(text, text, text) to hub_worker;
grant execute on function worker.lead_load_mark_loaded(text, text) to hub_worker;
grant execute on function worker.lead_load_finish(text, text, text, text) to hub_worker;
grant execute on function worker.lead_load_fail(text, text, text, boolean, boolean) to hub_worker;
grant execute on function worker.lead_load_reclaim(integer) to hub_worker;
grant execute on function worker.lead_load_counts() to hub_worker;
grant execute on function worker.prune_lead_load(integer) to hub_worker;

reset role;
