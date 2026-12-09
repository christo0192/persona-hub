-- Lead chat: a person asks the AI a question about one lead they may open; the worker answers it
-- from that lead's own record. The browser and the worker never share a channel: the browser writes
-- a question row through api.chat_ask and polls api.chat_poll; the worker claims the row, builds
-- the context through worker.chat_context (which never hands it the lead id or the user id) and
-- writes the checked answer through worker.chat_finish.
--
-- Tables (RLS on, no policies, no grant to any API role, like every private table):
--   private.chat_request   one question about one lead and its answer. The question is stored
--                          masked: structured personal data (emails, UPI handles, card, Aadhaar,
--                          PAN, phone numbers, long digit runs) by private.chat_mask_basic at
--                          insert, names by the worker's full masker before any model sees it
--                          (question_masked). A question that reaches a final state before the
--                          worker masked it is replaced by '[withheld]'. Rows cascade with the lead.
--   private.chat_usage     chat's ledger per IST day (asked, ran, failed, expired, refused, tokens,
--                          seconds); no lead id, no user id. The worker reads it through the view
--                          worker.chat_usage (select only).
--   private.chat_user_day  per user per IST day (asked, ran), for the daily cap; no lead id.
--
-- API (security definer as hub_api, search_path '', first statement private.current_access(),
-- then the rate limit, scope through private.in_scope, execute for authenticated only):
--   api.chat_open(p_lead_id text, p_before bigint default null)  rate chat_read
--   api.chat_ask(p_lead_id text, p_question text, p_client_key uuid)  rate chat
--   api.chat_poll(p_request_id bigint)  rate chat_poll
--   api.chat_clear(p_lead_id text)  rate chat_read
-- Unavailability is not an error: every result carries `status` (private.chat_status) and a
-- refused ask returns state 'refused' with that status.
--
-- Worker (security definer as hub_api, search_path '', execute for hub_worker only). Every write
-- is fenced on state 'running' and the caller's worker id:
--   worker.chat_claim(p_worker_id text, p_lease_s integer, p_queue_max_s integer)
--   worker.chat_set_question(p_request_id bigint, p_worker_id text, p_question text)
--   worker.chat_context(p_request_id bigint, p_worker_id text, p_opts jsonb)
--   worker.chat_group(p_request_id bigint, p_worker_id text, p_opts jsonb)
--   worker.chat_heartbeat(p_request_id bigint, p_worker_id text, p_lease_s integer,
--                         p_progress text default null, p_detail jsonb default null)
--   worker.chat_finish(p_request_id bigint, p_worker_id text, p_state text, p_answer jsonb,
--                      p_fail_reason text, p_run jsonb)
--   worker.chat_reclaim()
--   worker.prune_chat(p_keep_days integer)
--
-- Private helpers (revoked from every role): chat_mask_basic, chat_status, chat_turn,
-- chat_access, chat_refuse, chat_basis, chat_peer_ids, chat_cohort, chat_peer_replies.
--
-- Isolation: the context is built in SQL from the request row's lead only, after re-checking at
-- that moment that the asker may still open the lead (private.resolve_role and private.in_scope,
-- as the API does). Other leads appear only as counts of leads over a group of at least p_min
-- enrolled peers, each figure of at least p_cell leads, never with an id, a date or a quote; and,
-- only while the flag chat_peer_replies is true, as at most six advisor reply summaries of enrolled
-- peers with no id, date, call number or count (on by default; false leaves them out).
--
-- Changes to existing objects: four access-log actions (chat_ask, chat_answer, chat_read, chat_clear), three
-- rate-limit actions (chat 10, chat_poll 1200, chat_read 300 an hour), two flags (chat_roles, the
-- roles that may use chat, [] switches it off at once; chat_peer_replies, true), and
-- api.admin_access_log accepts the new actions (body otherwise unchanged).

set role hub_api;

-- ---------------------------------------------------------------------------
-- Tables
-- ---------------------------------------------------------------------------

create table private.chat_request (
  request_id      bigint generated always as identity primary key,
  user_id         uuid not null,
  lead_id         text not null references private.lead (lead_id) on delete cascade,
  client_key      uuid not null,
  asked_at        timestamptz not null default now(),
  question        text not null check (length(question) between 1 and 600),
  -- the worker's full masker has run over the question
  question_masked boolean not null default false,
  state           text not null default 'queued'
                  check (state in ('queued', 'running', 'done', 'failed', 'expired', 'refused')),
  progress        text not null default 'queued'
                  check (progress in ('queued', 'reading', 'asking', 'checking', 'finished')),
  progress_at     timestamptz not null default now(),
  progress_detail jsonb not null default '{}'::jsonb
                  check (jsonb_typeof(progress_detail) = 'object' and pg_column_size(progress_detail) <= 512),
  worker_id       text check (length(worker_id) <= 100),
  lease_until     timestamptz,
  attempts        smallint not null default 0 check (attempts between 0 and 3),
  started_at      timestamptz,
  finished_at     timestamptz,
  answer          jsonb check (answer is null
                    or (jsonb_typeof(answer) = 'object' and pg_column_size(answer) <= 16384)),
  fail_reason     text check (fail_reason ~ '^[a-z][a-z0-9_]{0,39}$'),
  -- numbers and codes only: model, prompt_version, seconds, tokens, context_chars, ran_model, checks
  run             jsonb not null default '{}'::jsonb
                  check (jsonb_typeof(run) = 'object' and pg_column_size(run) <= 1024),
  constraint chat_request_client_key unique (user_id, client_key),
  constraint chat_request_running_has_lease check (state <> 'running' or lease_until is not null),
  constraint chat_request_done_has_answer check ((state = 'done') = (answer is not null)),
  constraint chat_request_open_has_no_end check ((state in ('queued', 'running')) = (finished_at is null))
) with (fillfactor = 90);

-- one open question per user, across all leads
create unique index chat_request_one_open_idx on private.chat_request (user_id)
  where state in ('queued', 'running');
create index chat_request_thread_idx on private.chat_request (user_id, lead_id, request_id desc);
create index chat_request_queued_idx on private.chat_request (request_id) where state = 'queued';
create index chat_request_lease_idx on private.chat_request (lease_until) where state = 'running';
create index chat_request_asked_idx on private.chat_request (asked_at);
create index chat_request_lead_idx on private.chat_request (lead_id);

comment on table private.chat_request is
  'One question about one lead and its answer, readable by the person who asked only. Masked text '
  'only. Cascades with the lead; pruned by worker.prune_chat.';

-- chat's cost per IST day; kept apart from chat_request so a prune never lowers what was spent
create table private.chat_usage (
  day                 date primary key,
  asked               integer not null default 0 check (asked >= 0),
  ran                 integer not null default 0 check (ran >= 0),
  failed              integer not null default 0 check (failed >= 0),
  expired             integer not null default 0 check (expired >= 0),
  refused             integer not null default 0 check (refused >= 0),
  input_tokens        bigint not null default 0 check (input_tokens >= 0),
  cached_input_tokens bigint not null default 0 check (cached_input_tokens >= 0),
  output_tokens       bigint not null default 0 check (output_tokens >= 0),
  reasoning_tokens    bigint not null default 0 check (reasoning_tokens >= 0),
  seconds             numeric(12, 1) not null default 0 check (seconds >= 0)
);

-- per user per IST day, for the daily cap
create table private.chat_user_day (
  user_id uuid not null,
  day     date not null,
  asked   integer not null default 0 check (asked >= 0),
  ran     integer not null default 0 check (ran >= 0),
  primary key (user_id, day)
);

alter table private.chat_request enable row level security;
alter table private.chat_usage enable row level security;
alter table private.chat_user_day enable row level security;
revoke all on private.chat_request, private.chat_usage, private.chat_user_day
  from public, anon, authenticated, service_role;
revoke all on all sequences in schema private from public, anon, authenticated, service_role;

-- the worker reads the ledger and nothing else of chat directly
create view worker.chat_usage as select * from private.chat_usage;
revoke all on worker.chat_usage from public, anon, authenticated, service_role;
grant select on worker.chat_usage to hub_worker;

-- ---------------------------------------------------------------------------
-- Access-log actions, rate limits, flags
-- ---------------------------------------------------------------------------

alter table private.access_log drop constraint access_log_action_check;
alter table private.access_log add constraint access_log_action_check check (action in
  ('list', 'search', 'open_lead', 'lead_activity', 'call_card', 'mark_promise', 'export', 'signin',
   'admin', 'chat_ask', 'chat_answer', 'chat_read', 'chat_clear'));

alter table private.rate_limit drop constraint rate_limit_action_check;
alter table private.rate_limit add constraint rate_limit_action_check check (action in
  ('list', 'search', 'home', 'open', 'calls', 'mark', 'fresh', 'admin', 'me', 'options', 'persona',
   'chat', 'chat_poll', 'chat_read'));
insert into private.rate_limit (action, per_hour) values
  ('chat', 10), ('chat_poll', 1200), ('chat_read', 300);

-- chat_roles: the roles that may use chat; [] switches chat off for everyone at once.
-- chat_peer_replies: true (the default) adds advisor reply summaries of enrolled peers to the group
-- block; false leaves them out at once, with no deploy.
insert into private.app_flag (name, value) values
  ('chat_roles', '["pa", "manager", "leadership", "admin"]'::jsonb),
  ('chat_peer_replies', 'true'::jsonb);

-- ---------------------------------------------------------------------------
-- private.chat_mask_basic: structured personal data in typed text
-- ---------------------------------------------------------------------------
-- The SQL port of the worker's pattern pass (hub_worker.masking.PATTERNS, same order, same
-- placeholders): email, spoken email, UPI (known providers, then any handle@provider without a
-- domain ending), card, Aadhaar, PAN, phone, runs of 8+ digits. Names, spoken digits and the advisor
-- roster are left to the worker's masker. worker/tests/fixtures/mask_vectors.json holds the shared
-- vectors both sides are tested against.
--
-- After the phone pattern, typed text also loses phone numbers written in groups
-- (private.chat_mask_grouped_phone): the worker applies the same rule as a chat-only pattern, so
-- the shared PATTERNS stay as they are; the vectors' key chat_vectors covers it.

-- Phone numbers typed in groups: a run of digit groups joined by single spaces, hyphens or dots
-- (at least two groups), with an optional leading plus, holding 10 to 13 digits in all, becomes
-- [PHONE]. A run that a colon or slash continues ("2026-12-09 14:30", "10 12/2026") is a date or
-- a time and stays. Runs of other lengths stay (short counts, amounts with commas, dates).
create function private.chat_mask_grouped_phone(p_text text)
returns text
language plpgsql
immutable
set search_path = ''
as $$
declare
  v_rest   text;
  v_out    text;
  v_pos    integer;
  v_match  text;
  v_after  text;
  v_digits integer;
begin
  if p_text is null then
    return null;
  end if;
  v_rest := p_text;
  v_out := '';
  loop
    v_pos := regexp_instr(v_rest, '(?:\+|\m)\d+(?:[ .-]\d+)+\M');
    exit when v_pos = 0;
    v_match := regexp_substr(v_rest, '(?:\+|\m)\d+(?:[ .-]\d+)+\M');
    v_after := substr(v_rest, v_pos + length(v_match));
    v_digits := length(regexp_replace(v_match, '\D', '', 'g'));
    v_out := v_out || left(v_rest, v_pos - 1);
    if v_digits between 10 and 13 and v_after !~ '^[:/]\d'
       and left(v_rest, v_pos - 1) !~ '\d[:/]$' then
      v_out := v_out || '[PHONE]';
    else
      v_out := v_out || v_match;
    end if;
    v_rest := v_after;
  end loop;
  return v_out || v_rest;
end
$$;

create function private.chat_mask_basic(p_text text)
returns text
language sql
immutable
set search_path = ''
as $$
  select regexp_replace(private.chat_mask_grouped_phone(regexp_replace(regexp_replace(regexp_replace(
         regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(
           p_text,
           '\y[\w.\-+]+@[\w\-]+\.[a-zA-Z]{2,}\y', '[EMAIL]', 'g'),
           '\y[a-z0-9._]+(?:\s+(?:dot|underscore)\s+[a-z0-9._]+)*\s+(?:at\s+the\s+rate(?:\s+of)?|at)\s+[a-z]{2,15}\s+dot\s+(?:com|in|co|org|net|edu)\y',
           '[EMAIL]', 'gi'),
           '\y[\w.\-]+@(?:ybl|okaxis|oksbi|okhdfcbank|okicici|paytm|upi|ibl|apl|axl)\y', '[UPI]', 'gi'),
           '\y[\w.\-]{2,}@[a-z][a-z0-9]{1,20}\y(?!\.\w)', '[UPI]', 'gi'),
           '\y\d{4}[\s-]?\d{4}[\s-]?\d{4}[\s-]?\d{4}\y', '[CARD]', 'g'),
           '\y\d{4}\s?\d{4}\s?\d{4}\y', '[AADHAAR]', 'g'),
           '\y[A-Z]{5}\d{4}[A-Z]\y', '[PAN]', 'gi'),
           '(?:\+?91[\s\-]?)?\y[6-9]\d{9}\y', '[PHONE]', 'g')),
           '\y\d{8,}\y', '[DIGITS]', 'g')
$$;

comment on function private.chat_mask_basic(text) is
  'Structured personal data in typed text replaced by the worker''s placeholders ([EMAIL], [UPI], '
  '[CARD], [AADHAAR], [PAN], [PHONE], [DIGITS]), in the worker''s pattern order, plus phone numbers typed in '
  'groups (private.chat_mask_grouped_phone). Names are not masked here.';

-- ---------------------------------------------------------------------------
-- private.chat_access: a user's access as private.current_access() resolves it, without a JWT
-- ---------------------------------------------------------------------------
-- app_role 'none' when the user is unknown, disabled by an admin, inactive in HR, outside the
-- allowed domain or without a role.
create function private.chat_access(p_user_id uuid)
returns private.access_ctx
language plpgsql
stable
set search_path = ''
as $$
declare
  v_user private.app_user%rowtype;
  v_role private.role_resolution;
begin
  select * into v_user from private.app_user u where u.user_id = p_user_id;
  if not found or v_user.disabled_by_admin then
    return row(p_user_id, null, null, 'none', null)::private.access_ctx;
  end if;
  v_role := private.resolve_role(v_user.email);
  if v_role.app_role is null or v_role.app_role = 'none' then
    return row(p_user_id, v_user.email, v_role.person_id, 'none', v_role.pod)::private.access_ctx;
  end if;
  return row(p_user_id, v_user.email, v_role.person_id, v_role.app_role, v_role.pod)::private.access_ctx;
end
$$;

-- ---------------------------------------------------------------------------
-- private.chat_status: may this person ask now, and if not, why
-- ---------------------------------------------------------------------------
-- Reads the flag chat_roles, the worker's status row (sync_state analysis / chat), the ledgers
-- and the open questions. First match wins:
--   role          chat_roles missing, not an array, or without the caller's role
--   off           no status row, or detail.on is not true
--   hours         IST time outside [work_start, work_stop); opens_at = the next work_start
--   closing       at or after last_claim_at; opens_at = tomorrow's work_start
--   worker_down   beat_at missing or older than 120 seconds
--   floor | paused | unread
--                 detail.reason, with until = detail.until (any other reason: worker_down)
--   paused        the pause flag codex_paused_until is set and not passed
--   day_cap       answers today (ran) plus open questions >= day_max; opens_at = tomorrow's start
--   user_day_cap  the caller's answers today plus their open question >= user_day_max
--   one_at_a_time the caller has an open question (pending_lead_id: its lead, when in scope)
--   busy          queued questions >= queue_max
-- Time comes from private.now_ist() (so clock_override works in tests). The detail's numbers
-- never widen a cap: a missing or out-of-range day_max (0 to 2000), user_day_max (0 to 100) or
-- queue_max (1 to 100) falls back to 100, 20 and 20.
create function private.chat_status(v private.access_ctx)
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

  return jsonb_build_object(
    'available', v_reason is null,
    'reason', v_reason,
    'until', v_until,
    'opens_at', v_opens,
    'user_left_today', greatest(0, v_user_max - v_user_ran - v_user_open),
    'user_day_max', v_user_max,
    'typical_wait_s', v_wait,
    'pending_lead_id', v_pending);
end
$$;

-- ---------------------------------------------------------------------------
-- private.chat_turn: one row as the browser sees it
-- ---------------------------------------------------------------------------
-- Never the user id, the lead id, the worker id, the lease or the run figures.
create function private.chat_turn(r private.chat_request)
returns jsonb
language sql
stable
set search_path = ''
as $$
  select jsonb_build_object(
    'request_id', (r).request_id,
    'asked_at', (r).asked_at,
    'question', (r).question,
    'state', (r).state,
    'progress', (r).progress,
    'progress_at', (r).progress_at,
    'progress_detail', (r).progress_detail,
    'answer', (r).answer,
    'fail_reason', (r).fail_reason,
    'finished_at', (r).finished_at,
    'waited_s', greatest(0, round(extract(epoch from coalesce((r).finished_at, now()) - (r).asked_at)))::integer)
$$;

-- ---------------------------------------------------------------------------
-- private.chat_refuse: the worker-side refusal of a request whose asker lost access
-- ---------------------------------------------------------------------------
-- State refused with the reason, the question withheld when the worker had not masked it yet,
-- counted in chat_usage.refused and logged as chat_answer (who, which lead, the reason).
create function private.chat_refuse(p_request_id bigint, p_reason text, v private.access_ctx)
returns void
language plpgsql
volatile
set search_path = ''
as $$
declare
  v_lead text;
begin
  update private.chat_request r
     set state = 'refused', progress = 'finished', progress_at = now(), finished_at = now(),
         fail_reason = p_reason,
         question = case when r.question_masked then r.question else '[withheld]' end
   where r.request_id = p_request_id
  returning r.lead_id into v_lead;

  insert into private.chat_usage as u (day, refused) values (private.today_ist(), 1)
  on conflict (day) do update set refused = u.refused + 1;

  insert into private.access_log (user_id, app_role, action, lead_id, filters, rows_returned)
  values ((v).user_id, coalesce((v).app_role, 'none'), 'chat_answer', v_lead,
          jsonb_build_object('request_id', p_request_id, 'state', 'refused', 'fail_reason', p_reason), 0);
end
$$;

-- ---------------------------------------------------------------------------
-- The group of enrolled leads like this one: basis, peers, figures, peer replies
-- ---------------------------------------------------------------------------

-- Lead ids of the leads in a basis ({persona_code, experience_band, role_domain}, a null key is
-- not used): not the lead itself, not removed, not erased, not a prior customer, analysed (at
-- least one stored item); enrolled only when p_enrolled_only. Ids stay inside the database: only
-- private.chat_cohort and private.chat_peer_replies call it, and they return counts and codes.
create function private.chat_peer_ids(p_lead_id text, p_basis jsonb, p_enrolled_only boolean)
returns text[]
language sql
stable
set search_path = ''
as $$
  select coalesce(array_agg(l.lead_id order by l.lead_id), '{}'::text[])
    from private.lead l
    left join private.lead_persona lp on lp.lead_id = l.lead_id
   where l.lead_id <> p_lead_id
     and l.removed_at is null
     and not l.prior_customer
     and (not p_enrolled_only or l.enrolled or l.stage = 'enrolled')
     and not exists (select 1 from private.erasure_suppression s where s.lead_id = l.lead_id)
     and exists (select 1 from private.lead_item i where i.lead_id = l.lead_id)
     and ((p_basis ->> 'persona_code') is null or lp.persona_code = (p_basis ->> 'persona_code'))
     and ((p_basis ->> 'experience_band') is null or l.experience_band = (p_basis ->> 'experience_band'))
     and ((p_basis ->> 'role_domain') is null or l.role_domain = (p_basis ->> 'role_domain'))
$$;

-- The first basis with at least p_min enrolled peers, in this order: persona, experience band and
-- role domain; persona and experience band; persona and role domain; persona; experience band and
-- role domain. The persona is the lead's counted persona, or for a provisional lead (PROV) its
-- suggested persona (best_fit true). A basis that needs a value the lead does not have is skipped.
-- Returns {kind, persona_code, best_fit, experience_band, role_domain, leads} or null.
create function private.chat_basis(p_lead_id text, p_min integer)
returns jsonb
language plpgsql
stable
set search_path = ''
as $$
declare
  v_code  text;
  v_sugg  text;
  v_pc    text;
  v_best  boolean;
  v_band  text;
  v_role  text;
  v_c     record;
  v_basis jsonb;
  v_n     integer;
begin
  select lp.persona_code, lp.persona_suggested, nullif(btrim(l.experience_band), ''), nullif(btrim(l.role_domain), '')
    into v_code, v_sugg, v_band, v_role
    from private.lead l
    left join private.lead_persona lp on lp.lead_id = l.lead_id
   where l.lead_id = p_lead_id;
  if not found then
    return null;
  end if;
  v_best := false;
  if v_code ~ '^P[0-9]{2}$' then
    v_pc := v_code;
  elsif v_code = 'PROV' and v_sugg is not null then
    v_pc := v_sugg;
    v_best := true;
  end if;

  for v_c in
    select * from (values
      (1, 'persona_experience_role', true, true, true),
      (2, 'persona_experience', true, true, false),
      (3, 'persona_role', true, false, true),
      (4, 'persona', true, false, false),
      (5, 'experience_role', false, true, true)) as c (n, kind, use_p, use_e, use_r)
    order by c.n
  loop
    continue when (v_c.use_p and v_pc is null) or (v_c.use_e and v_band is null) or (v_c.use_r and v_role is null);
    v_basis := jsonb_build_object(
      'kind', v_c.kind,
      'persona_code', case when v_c.use_p then v_pc end,
      'best_fit', v_c.use_p and v_best,
      'experience_band', case when v_c.use_e then v_band end,
      'role_domain', case when v_c.use_r then v_role end);
    v_n := cardinality(private.chat_peer_ids(p_lead_id, v_basis, true));
    if v_n >= p_min then
      return v_basis || jsonb_build_object('leads', v_n);
    end if;
  end loop;
  return null;
end
$$;

-- What worked with enrolled leads like this one, as counts of leads (never of rows):
--   {basis, leads, median_connected_calls_before_sale, median_days_entry_to_sale,
--    objections: top 5 [{code, label, leads, share, advanced_share}],
--    motivations, pains: top 5 [{code, label, leads, share}],
--    own: this lead's own objection themes and motivation categories
--         [{kind, code, label, leads, share, advanced_share, all_share}]}
-- share = leads / peers; advanced_share = the share of the peers' exchanges on that theme whose
-- outcome is advanced; all_share = the share among all analysed leads of the same basis, enrolled
-- or not. A figure resting on fewer than p_cell leads is left out (a median, a row, an
-- advanced_share or an all_share); null when no basis has p_min peers or nothing is left.
-- Codes, labels and numbers only.
create function private.chat_cohort(p_lead_id text, p_min integer, p_cell integer)
returns jsonb
language plpgsql
stable
set search_path = ''
as $$
declare
  v_basis   jsonb;
  v_peers   text[];
  v_all     text[];
  v_n       integer;
  v_all_n   integer;
  v_k       integer;
  v_calls   numeric;
  v_days    numeric;
  v_obj     jsonb;
  v_mot     jsonb;
  v_pain    jsonb;
  v_own     jsonb;
begin
  v_basis := private.chat_basis(p_lead_id, p_min);
  if v_basis is null then
    return null;
  end if;
  v_peers := private.chat_peer_ids(p_lead_id, v_basis, true);
  v_all := private.chat_peer_ids(p_lead_id, v_basis, false);
  v_n := cardinality(v_peers);
  v_all_n := cardinality(v_all);

  select count(*), percentile_cont(0.5) within group (order by x.n)
    into v_k, v_calls
    from (select (select count(*) from private.call c
                   where c.lead_id = l.lead_id and c.connected
                     and (c.started_at at time zone 'Asia/Kolkata')::date < l.sale_date) as n
            from private.lead l
           where l.lead_id = any (v_peers) and l.sale_date is not null) as x;
  if v_k < p_cell then
    v_calls := null;
  end if;

  select count(*), percentile_cont(0.5) within group (order by l.sale_date - l.entry_date)
    into v_k, v_days
    from private.lead l
   where l.lead_id = any (v_peers) and l.sale_date is not null and l.entry_date is not null
     and l.sale_date >= l.entry_date;
  if v_k < p_cell then
    v_days := null;
  end if;

  with cat as (
    select x.kind, x.code, count(distinct x.lead_id) filter (where x.lead_id = any (v_peers)) as leads,
           count(distinct x.lead_id) as all_leads
      from (select i.kind, i.category as code, i.lead_id
              from private.lead_item i
             where i.lead_id = any (v_all) and i.category is not null
               and i.kind in ('objection', 'motivation', 'pain') and i.source in ('stated', 'confirmed_summary')
            union all
            select 'objection', ox.objection_theme, ox.lead_id
              from private.objection_exchange ox
             where ox.lead_id = any (v_all)) as x
     group by x.kind, x.code
  ),
  adv as (
    select ox.objection_theme as code,
           count(distinct ox.lead_id) as leads,
           count(*) as exchanges,
           count(*) filter (where ox.outcome = 'advanced') as advanced
      from private.objection_exchange ox
     where ox.lead_id = any (v_peers)
     group by ox.objection_theme
  ),
  fig as (
    select c.kind, c.code, tl.label, c.leads, c.all_leads,
           round(c.leads::numeric / nullif(v_n, 0), 2) as share,
           case when a.leads >= p_cell then round(a.advanced::numeric / nullif(a.exchanges, 0), 2) end
             as advanced_share,
           case when c.all_leads >= p_cell then round(c.all_leads::numeric / nullif(v_all_n, 0), 2) end
             as all_share
      from cat c
      left join adv a on c.kind = 'objection' and a.code = c.code
      left join app.taxonomy_label tl on tl.code = c.code
     where c.leads >= p_cell
  ),
  own as (
    select 'objection'::text as kind, i.category as code
      from private.lead_item i
     where i.lead_id = p_lead_id and i.kind = 'objection' and i.category is not null
       and i.source in ('stated', 'confirmed_summary')
    union
    select 'objection', ox.objection_theme from private.objection_exchange ox where ox.lead_id = p_lead_id
    union
    select 'motivation', i.category
      from private.lead_item i
     where i.lead_id = p_lead_id and i.kind = 'motivation' and i.category is not null
       and i.source in ('stated', 'confirmed_summary')
  )
  select
    (select coalesce(jsonb_agg(jsonb_build_object('code', t.code, 'label', t.label, 'leads', t.leads,
                                                  'share', t.share, 'advanced_share', t.advanced_share)
                               order by t.leads desc, t.code), '[]'::jsonb)
       from (select * from fig where fig.kind = 'objection' order by fig.leads desc, fig.code limit 5) as t),
    (select coalesce(jsonb_agg(jsonb_build_object('code', t.code, 'label', t.label, 'leads', t.leads,
                                                  'share', t.share)
                               order by t.leads desc, t.code), '[]'::jsonb)
       from (select * from fig where fig.kind = 'motivation' order by fig.leads desc, fig.code limit 5) as t),
    (select coalesce(jsonb_agg(jsonb_build_object('code', t.code, 'label', t.label, 'leads', t.leads,
                                                  'share', t.share)
                               order by t.leads desc, t.code), '[]'::jsonb)
       from (select * from fig where fig.kind = 'pain' order by fig.leads desc, fig.code limit 5) as t),
    (select coalesce(jsonb_agg(jsonb_build_object('kind', f.kind, 'code', f.code, 'label', f.label,
                                                  'leads', f.leads, 'share', f.share,
                                                  'advanced_share', f.advanced_share, 'all_share', f.all_share)
                               order by f.kind, f.leads desc, f.code), '[]'::jsonb)
       from own o join fig f on f.kind = o.kind and f.code = o.code)
    into v_obj, v_mot, v_pain, v_own;

  if v_calls is null and v_days is null and v_obj = '[]'::jsonb and v_mot = '[]'::jsonb
     and v_pain = '[]'::jsonb and v_own = '[]'::jsonb then
    return null;
  end if;

  return jsonb_build_object(
    'basis', v_basis,
    'leads', v_n,
    'median_connected_calls_before_sale', round(v_calls, 1),
    'median_days_entry_to_sale', round(v_days, 1),
    'objections', v_obj,
    'motivations', v_mot,
    'pains', v_pain,
    'own', v_own);
end
$$;

-- Advisor reply summaries of enrolled peers in the same basis, for the objection themes this lead
-- has itself raised, only themes raised by at least p_cell peers, only exchanges whose outcome is
-- advanced: at most one per peer lead, two per theme, six in all, newest first. Each row is
-- {theme_code, theme_label, reply_summary (300 characters)}: never the lead's quote, the advisor's
-- turn, an id, a date, a call number or a count.
create function private.chat_peer_replies(p_lead_id text, p_basis jsonb, p_cell integer)
returns jsonb
language sql
stable
set search_path = ''
as $$
  with peers as (
    select unnest(private.chat_peer_ids(p_lead_id, p_basis, true)) as lead_id
  ),
  own as (
    select i.category as code
      from private.lead_item i
     where i.lead_id = p_lead_id and i.kind = 'objection' and i.category is not null
       and i.source in ('stated', 'confirmed_summary')
    union
    select ox.objection_theme from private.objection_exchange ox where ox.lead_id = p_lead_id
  ),
  raised as (
    select x.code
      from (select i.category as code, i.lead_id
              from private.lead_item i join peers p on p.lead_id = i.lead_id
             where i.kind = 'objection' and i.category is not null and i.source in ('stated', 'confirmed_summary')
            union
            select ox.objection_theme, ox.lead_id
              from private.objection_exchange ox join peers p on p.lead_id = ox.lead_id) as x
     where x.code in (select own.code from own)
     group by x.code
    having count(distinct x.lead_id) >= p_cell
  ),
  candidate as (
    select ox.objection_theme as code, ox.advisor_reply_summary as reply, ox.lead_id,
           c.started_at, ox.exchange_id
      from private.objection_exchange ox
      join peers p on p.lead_id = ox.lead_id
      left join private.call c on c.call_id = ox.call_id and c.lead_id = ox.lead_id
     where ox.outcome = 'advanced'
       and ox.objection_theme in (select raised.code from raised)
       and nullif(btrim(ox.advisor_reply_summary), '') is not null
  ),
  one_per_lead as (
    select cd.*, row_number() over (partition by cd.lead_id
                                    order by cd.started_at desc nulls last, cd.exchange_id desc) as rn
      from candidate cd
  ),
  two_per_theme as (
    select o.*, row_number() over (partition by o.code
                                   order by o.started_at desc nulls last, o.exchange_id desc) as tn
      from one_per_lead o
     where o.rn = 1
  ),
  top as (
    select t.* from two_per_theme t where t.tn <= 2
     order by t.started_at desc nulls last, t.exchange_id desc
     limit 6
  )
  select coalesce(jsonb_agg(jsonb_build_object('theme_code', t.code, 'theme_label', tl.label,
                                               'reply_summary', left(t.reply, 300))
                            order by t.started_at desc nulls last, t.exchange_id desc), '[]'::jsonb)
    from top t left join app.taxonomy_label tl on tl.code = t.code
$$;

-- ---------------------------------------------------------------------------
-- api.chat_open: the caller's thread on one lead
-- ---------------------------------------------------------------------------
-- {status, keep_days, turns (the caller's own, newest first, 10 a page before p_before), more,
--  pending (the caller's open turn on this lead, or null)}. not_found for a lead out of scope or
-- removed. Logged chat_read only when at least one turn is returned.
create function api.chat_open(p_lead_id text, p_before bigint default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v         private.access_ctx;
  v_lead    private.lead%rowtype;
  v_turns   jsonb;
  v_n       integer;
  v_more    boolean;
  v_pending jsonb;
  v_detail  jsonb;
  v_keep    integer;
begin
  v := private.current_access();
  perform private.rate_check(v, 'chat_read');
  perform private.valid_lead_id(p_lead_id);
  if p_before is not null and p_before < 1 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'before';
  end if;

  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found or not private.in_scope(v_lead, v) then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  select coalesce(jsonb_agg(t.j order by t.request_id desc) filter (where t.rn <= 10), '[]'::jsonb),
         count(*) filter (where t.rn <= 10),
         coalesce(bool_or(t.rn > 10), false)
    into v_turns, v_n, v_more
    from (select r.request_id, private.chat_turn(r) as j, row_number() over (order by r.request_id desc) as rn
            from private.chat_request r
           where r.user_id = v.user_id and r.lead_id = v_lead.lead_id
             and (p_before is null or r.request_id < p_before)
           order by r.request_id desc
           limit 11) as t;

  select private.chat_turn(r) into v_pending
    from private.chat_request r
   where r.user_id = v.user_id and r.lead_id = v_lead.lead_id and r.state in ('queued', 'running')
   order by r.request_id desc
   limit 1;

  select s.detail into v_detail from private.sync_state s where s.lane = 'analysis' and s.source = 'chat';
  v_keep := case
    when jsonb_typeof(v_detail -> 'keep_days') = 'number' and (v_detail ->> 'keep_days') ~ '^[0-9]{1,3}$'
         and (v_detail ->> 'keep_days')::integer between 3 and 90 then (v_detail ->> 'keep_days')::integer
    else 30 end;

  if v_n > 0 then
    perform private.log_access(v, 'chat_read', v_lead.lead_id,
      jsonb_build_object('page', p_before is not null), v_n);
  end if;

  return jsonb_build_object(
    'status', private.chat_status(v),
    'keep_days', v_keep,
    'turns', v_turns,
    'more', v_more,
    'pending', v_pending);
end
$$;

-- ---------------------------------------------------------------------------
-- api.chat_ask: put one question about one lead in the queue
-- ---------------------------------------------------------------------------
-- Writes refused while writes are paused (maintenance). The question loses control characters
-- (a newline stays), runs of spaces become one, three or more newlines become two, the ends are
-- trimmed; 2 to 500 characters, else invalid_argument (question). The same client key again
-- returns the same request (no new row, nothing counted, nothing logged); a client key already
-- used on another lead is invalid_argument (client_key). When chat is not available the result is
-- {request_id: null, state: 'refused', position: null, status}: nothing stored but the log row
-- (filters {refused: reason}) and chat_usage.refused. Otherwise the masked question is queued,
-- counted (chat_user_day.asked, chat_usage.asked), the thread is cut to its newest 100 turns, and
-- {request_id, state: 'queued', position, status} returns; position = queued questions ahead.
create function api.chat_ask(p_lead_id text, p_question text, p_client_key uuid)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_lead   private.lead%rowtype;
  v_row    private.chat_request%rowtype;
  v_q      text;
  v_status jsonb;
  v_id     bigint;
  v_con    text;
  v_today  date;
begin
  v := private.current_access();
  perform private.rate_check(v, 'chat');
  perform private.require_writable();
  perform private.valid_lead_id(p_lead_id);
  if p_client_key is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'client_key';
  end if;

  v_q := replace(replace(coalesce(p_question, ''), E'\r\n', E'\n'), E'\r', E'\n');
  v_q := regexp_replace(v_q, '[\t\f\v  -   　]', ' ', 'g');
  v_q := regexp_replace(v_q, '[\u0001-\u0008\u000b-\u001f\u007f-\u009f​-‏ -‮⁠-⁤﻿]', '', 'g');
  v_q := regexp_replace(v_q, ' {2,}', ' ', 'g');
  v_q := regexp_replace(v_q, ' ?\n ?', E'\n', 'g');
  v_q := regexp_replace(v_q, '\n{3,}', E'\n\n', 'g');
  v_q := btrim(v_q, E' \n');
  if char_length(v_q) < 2 or char_length(v_q) > 500 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'question';
  end if;

  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found or not private.in_scope(v_lead, v) then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  -- the same ask again (a retried POST) returns the request it made
  select * into v_row from private.chat_request r where r.user_id = v.user_id and r.client_key = p_client_key;
  if found then
    if v_row.lead_id <> v_lead.lead_id then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'client_key';
    end if;
    return jsonb_build_object(
      'request_id', v_row.request_id,
      'state', v_row.state,
      'position', case when v_row.state = 'queued' then
        (select count(*) from private.chat_request q where q.state = 'queued' and q.request_id < v_row.request_id) end,
      'status', private.chat_status(v));
  end if;

  v_today := private.today_ist();
  -- one ask at a time across all users until commit, so the day's cap and the queue limit cannot
  -- be overshot by asks that check the status at the same moment
  perform pg_catalog.pg_advisory_xact_lock(7310245188011);
  v_status := private.chat_status(v);

  if (v_status ->> 'available')::boolean then
    begin
      insert into private.chat_request (user_id, lead_id, client_key, question)
      values (v.user_id, v_lead.lead_id, p_client_key, private.chat_mask_basic(v_q))
      returning request_id into v_id;
    exception when unique_violation then
      get stacked diagnostics v_con = constraint_name;
      if v_con = 'chat_request_client_key' then
        -- the same ask, committed by a parallel call a moment ago
        select * into v_row from private.chat_request r where r.user_id = v.user_id and r.client_key = p_client_key;
        if v_row.lead_id <> v_lead.lead_id then
          raise exception 'invalid_argument' using errcode = '22023', detail = 'client_key';
        end if;
        return jsonb_build_object(
          'request_id', v_row.request_id,
          'state', v_row.state,
          'position', case when v_row.state = 'queued' then
            (select count(*) from private.chat_request q where q.state = 'queued' and q.request_id < v_row.request_id) end,
          'status', private.chat_status(v));
      end if;
      -- another open question of this user, committed by a parallel call
      v_status := private.chat_status(v);
      if (v_status ->> 'available')::boolean then
        v_status := v_status || jsonb_build_object('available', false, 'reason', 'one_at_a_time');
      end if;
    end;
  end if;

  if v_id is null then
    insert into private.chat_usage as u (day, refused) values (v_today, 1)
    on conflict (day) do update set refused = u.refused + 1;
    perform private.log_access(v, 'chat_ask', v_lead.lead_id,
      jsonb_build_object('refused', v_status ->> 'reason'), 0);
    return jsonb_build_object('request_id', null, 'state', 'refused', 'position', null, 'status', v_status);
  end if;

  insert into private.chat_user_day as d (user_id, day, asked) values (v.user_id, v_today, 1)
  on conflict (user_id, day) do update set asked = d.asked + 1;
  insert into private.chat_usage as u (day, asked) values (v_today, 1)
  on conflict (day) do update set asked = u.asked + 1;

  -- the thread keeps its newest 100 turns (an open turn is never deleted)
  delete from private.chat_request r
   where r.request_id in (
     select t.request_id
       from (select q.request_id, q.state, row_number() over (order by q.request_id desc) as rn
               from private.chat_request q
              where q.user_id = v.user_id and q.lead_id = v_lead.lead_id) as t
      where t.rn > 100 and t.state not in ('queued', 'running'));

  perform private.log_access(v, 'chat_ask', v_lead.lead_id, jsonb_build_object('request_id', v_id), 1);

  return jsonb_build_object(
    'request_id', v_id,
    'state', 'queued',
    'position', (select count(*) from private.chat_request q where q.state = 'queued' and q.request_id < v_id),
    'status', private.chat_status(v));
end
$$;

-- ---------------------------------------------------------------------------
-- api.chat_poll: one of the caller's questions, as it stands
-- ---------------------------------------------------------------------------
-- The caller's own row only, and only while its lead is still in the caller's scope; not_found
-- otherwise (existence is never revealed). Not logged. The turn plus position (while queued, else
-- null) and status.
create function api.chat_poll(p_request_id bigint)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v      private.access_ctx;
  v_row  private.chat_request%rowtype;
  v_lead private.lead%rowtype;
begin
  v := private.current_access();
  perform private.rate_check(v, 'chat_poll');
  if p_request_id is null or p_request_id < 1 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'request_id';
  end if;

  select * into v_row from private.chat_request r where r.request_id = p_request_id and r.user_id = v.user_id;
  if not found then
    raise exception 'not_found' using errcode = 'P0002';
  end if;
  select * into v_lead from private.lead l where l.lead_id = v_row.lead_id;
  if not found or not private.in_scope(v_lead, v) then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  return private.chat_turn(v_row) || jsonb_build_object(
    'position', case when v_row.state = 'queued' then
      (select count(*) from private.chat_request q where q.state = 'queued' and q.request_id < v_row.request_id) end,
    'status', private.chat_status(v));
end
$$;

-- ---------------------------------------------------------------------------
-- api.chat_clear: delete the caller's finished turns on one lead
-- ---------------------------------------------------------------------------
-- Writes refused while writes are paused (maintenance). not_found for a lead out of scope or
-- removed. Deletes only the caller's own turns on this lead that are finished (never a queued or
-- running one, never another person's). The ledgers (chat_usage, chat_user_day) are not touched,
-- so a clear never lowers what was spent or the daily count. Logged chat_clear with rows_returned
-- = the rows deleted. Returns {ok, deleted}.
create function api.chat_clear(p_lead_id text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v      private.access_ctx;
  v_lead private.lead%rowtype;
  v_n    integer;
begin
  v := private.current_access();
  perform private.rate_check(v, 'chat_read');
  perform private.require_writable();
  perform private.valid_lead_id(p_lead_id);

  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found or not private.in_scope(v_lead, v) then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  delete from private.chat_request r
   where r.user_id = v.user_id and r.lead_id = v_lead.lead_id and r.state not in ('queued', 'running');
  get diagnostics v_n = row_count;

  perform private.log_access(v, 'chat_clear', v_lead.lead_id, null, v_n);
  return jsonb_build_object('ok', true, 'deleted', v_n);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_claim: expire stale questions, then take the oldest queued one
-- ---------------------------------------------------------------------------
-- Queued rows older than p_queue_max_s become expired (fail_reason expired, question withheld
-- unless masked, counted in chat_usage.expired). Then the oldest queued row (for update skip
-- locked) becomes running with this worker id, a lease of p_lease_s, attempts + 1 and progress
-- reading. Returns {request_id, question, question_masked} or null: never the lead id or the user
-- id. p_worker_id 1 to 100 characters, p_lease_s 30 to 600, p_queue_max_s 30 to 900.
create function worker.chat_claim(p_worker_id text, p_lease_s integer, p_queue_max_s integer)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_expired bigint;
  v_id      bigint;
  v_q       text;
  v_masked  boolean;
begin
  if p_worker_id is null or length(p_worker_id) not between 1 and 100 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_worker_id';
  end if;
  if p_lease_s is null or p_lease_s not between 30 and 600 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_lease_s';
  end if;
  if p_queue_max_s is null or p_queue_max_s not between 30 and 900 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_queue_max_s';
  end if;

  update private.chat_request r
     set state = 'expired', progress = 'finished', progress_at = now(), finished_at = now(),
         fail_reason = 'expired',
         question = case when r.question_masked then r.question else '[withheld]' end
   where r.state = 'queued' and r.asked_at < now() - make_interval(secs => p_queue_max_s);
  get diagnostics v_expired = row_count;
  if v_expired > 0 then
    insert into private.chat_usage as u (day, expired) values (private.today_ist(), v_expired)
    on conflict (day) do update set expired = u.expired + excluded.expired;
  end if;

  select r.request_id into v_id
    from private.chat_request r
   where r.state = 'queued'
   order by r.request_id
   limit 1
     for update skip locked;
  if not found then
    return null;
  end if;

  update private.chat_request r
     set state = 'running', worker_id = p_worker_id, lease_until = now() + make_interval(secs => p_lease_s),
         attempts = r.attempts + 1, started_at = now(), progress = 'reading', progress_at = now()
   where r.request_id = v_id
  returning r.question, r.question_masked into v_q, v_masked;

  return jsonb_build_object('request_id', v_id, 'question', v_q, 'question_masked', v_masked);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_set_question: the question as the worker's full masker left it
-- ---------------------------------------------------------------------------
-- Fenced. p_question 1 to 600 characters ('[withheld]' when the masker refused it). Sets
-- question_masked. Returns whether the fence held.
create function worker.chat_set_question(p_request_id bigint, p_worker_id text, p_question text)
returns boolean
language plpgsql
volatile
security definer
set search_path = ''
as $$
begin
  if p_question is null or length(p_question) not between 1 and 600 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_question';
  end if;
  update private.chat_request r
     set question = p_question, question_masked = true
   where r.request_id = p_request_id and r.state = 'running' and r.worker_id = p_worker_id;
  return found;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_context: the record of the request's lead, after re-checking access
-- ---------------------------------------------------------------------------
-- Fenced: null when the request is not running under this worker id (the worker then stops
-- without writing). Re-checks, at this moment, that the asker may still open the lead: an
-- app_user row not disabled by an admin, a role (private.resolve_role) that is in chat_roles, and
-- the lead in scope (private.in_scope). On a failed check the request is refused (fail_reason
-- role when only chat_roles refuses, else scope_lost), counted and logged, and
-- {"refused": "<reason>"} returns with no context built.
-- p_opts: {"turns": 0 to 6, default 3}.
-- Otherwise the context of the request's lead ONLY (other leads never appear; the group figures
-- come from worker.chat_group): {today, lead, persona, story, calls, items, promises, exchanges,
-- not_enrolled, skill_gaps, dials, activity, playbook, turns}. Text was masked when it was
-- written. Ids (call, item, promise) stay in the JSON for citation; the lead id, the user id, the
-- CRM record id, the city and any owner or manager name are never in it.
create function worker.chat_context(p_request_id bigint, p_worker_id text, p_opts jsonb)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_row    private.chat_request%rowtype;
  v_ctx    private.access_ctx;
  v_lead   private.lead%rowtype;
  v_roles  jsonb;
  v_turns  integer;
  v_today  date;
  v_now    timestamptz;
  v_due    date;
  v_state  record;
  v_card   jsonb;
  v_code   text;
  v_sugg   text;
  v_pc     text;
  v_best   boolean;
  v_ne     jsonb;
  v_gaps   jsonb;
  v_dials  jsonb;
  v_sums   jsonb;
begin
  if p_opts is not null and jsonb_typeof(p_opts) is distinct from 'object' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_opts';
  end if;
  v_turns := 3;
  if p_opts ? 'turns' then
    if jsonb_typeof(p_opts -> 'turns') is distinct from 'number' or (p_opts ->> 'turns') !~ '^[0-6]$' then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'turns';
    end if;
    v_turns := (p_opts ->> 'turns')::integer;
  end if;

  select * into v_row from private.chat_request r
   where r.request_id = p_request_id and r.state = 'running' and r.worker_id = p_worker_id
     for update;
  if not found then
    return null;
  end if;

  -- the asker's access now, as the API would resolve it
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

  v_today := private.today_ist();
  v_now := private.now_ist() at time zone 'Asia/Kolkata';

  select min(private.promise_due(p.due_on, p.made_on)) into v_due
    from private.promise p
   where p.lead_id = v_lead.lead_id and p.state = 'open'
     and not exists (select 1 from private.promise_mark m
                      where m.lead_id = p.lead_id and m.promise_key = p.promise_key);
  select * into v_state
    from private.lead_state(v_lead.enrolled, v_lead.status_bucket, v_lead.stage, v_lead.n_attempts,
                            (v_lead.last_connected_at at time zone 'Asia/Kolkata')::date,
                            v_lead.followup_on, v_lead.recontact_on, v_due, v_today);

  select li.card into v_card from private.lead_insight li where li.lead_id = v_lead.lead_id;
  v_sums := case when jsonb_typeof(v_card -> 'call_summaries') = 'array' then v_card -> 'call_summaries'
                 else '[]'::jsonb end;

  select lp.persona_code, lp.persona_suggested into v_code, v_sugg
    from private.lead_persona lp where lp.lead_id = v_lead.lead_id;
  v_best := false;
  if v_code ~ '^P[0-9]{2}$' then
    v_pc := v_code;
  elsif v_code = 'PROV' and v_sugg is not null then
    v_pc := v_sugg;
    v_best := true;
  end if;

  v_ne := private.not_enrolled_note(v_lead.lead_id);
  v_gaps := private.gap_agreement(v_lead.lead_id);
  v_dials := private.lead_dials(v_lead.lead_id, 400);

  return jsonb_build_object(
    'today', v_today,
    'lead', jsonb_build_object(
      'status_bucket', v_lead.status_bucket,
      'lead_status', v_lead.lead_status,
      'stage', v_lead.stage,
      'enrolled', v_lead.enrolled or v_lead.stage = 'enrolled',
      'prior_customer', v_lead.prior_customer,
      'entry_date', v_lead.entry_date,
      'sale_date', v_lead.sale_date,
      'experience_band', v_lead.experience_band,
      'role_domain', v_lead.role_domain,
      'course', v_lead.course,
      'channel', v_lead.channel,
      'calls_dialled', v_lead.n_attempts,
      'calls_connected', v_lead.n_connected,
      'first_call_at', v_lead.first_attempt_at,
      'last_call_at', v_lead.last_attempt_at,
      'last_connected_at', v_lead.last_connected_at,
      'followup_on', v_lead.followup_on,
      'recontact_on', v_lead.recontact_on,
      'todo_state', v_state.state,
      'todo_reason', v_state.todo,
      'promise_due', case when v_state.state in ('overdue', 'due_today', 'promise_open') then v_due end,
      'asker_is_owner', coalesce(v_lead.owner_person_id = v_ctx.person_id, false)),
    'persona', (
      select jsonb_build_object(
               'code', lp.persona_code,
               'name', pa.name,
               'suggested', lp.persona_suggested,
               'suggested_name', ps.name,
               'reason', left(case when jsonb_typeof(lp.placement -> 'reason') = 'string'
                                   then lp.placement ->> 'reason' end, 300))
        from private.lead_persona lp
        left join app.persona pa on pa.pid = lp.persona_code
        left join app.persona ps on ps.pid = lp.persona_suggested
       where lp.lead_id = v_lead.lead_id),
    'story', case
      when jsonb_typeof(v_card -> 'story') = 'object' and jsonb_typeof(v_card #> '{story,text}') = 'string' then
        jsonb_build_object(
          'text', left(v_card #>> '{story,text}', 600),
          'what_changed', case when jsonb_typeof(v_card #> '{story,what_changed}') = 'string'
                               then left(v_card #>> '{story,what_changed}', 240) end,
          'as_of_call_id', case when jsonb_typeof(v_card #> '{story,as_of_call_id}') = 'string'
                                then v_card #>> '{story,as_of_call_id}' end,
          'stale', case when jsonb_typeof(v_card #> '{story,stale}') = 'boolean'
                        then v_card #> '{story,stale}' end,
          'situation', null)
      when jsonb_typeof(v_card -> 'situation') = 'string' and btrim(v_card ->> 'situation') <> '' then
        jsonb_build_object('text', null, 'what_changed', null, 'as_of_call_id', null, 'stale', null,
                           'situation', left(v_card ->> 'situation', 600))
    end,
    'calls', coalesce((
      select jsonb_agg(jsonb_build_object(
               'call_id', c.call_id,
               'call_no', c.call_no,
               'started_at', c.started_at,
               'duration_ms', c.duration_ms,
               'connected', c.connected,
               'by_asker', coalesce(c.pa_person_id = v_ctx.person_id, false),
               'summary', left(coalesce(
                 (select e ->> 'summary' from jsonb_array_elements(v_sums) as s (e)
                   where jsonb_typeof(e) = 'object' and e ->> 'call_id' = c.call_id
                     and jsonb_typeof(e -> 'summary') = 'string'
                   limit 1),
                 (select ca.card ->> 'summary' from private.call_analysis ca
                   where ca.call_id = c.call_id and ca.lead_id = c.lead_id
                     and jsonb_typeof(ca.card -> 'summary') = 'string'
                   order by ca.version desc limit 1)), 200))
             order by c.started_at desc, c.call_id desc)
        from (select * from private.call cc where cc.lead_id = v_lead.lead_id
               order by cc.started_at desc, cc.call_id desc limit 12) as c), '[]'::jsonb),
    'items', coalesce((
      select jsonb_agg(jsonb_build_object(
               'item_id', i.item_id,
               'call_id', i.call_id,
               'call_no', c.call_no,
               'call_started_at', i.call_started_at,
               'kind', i.kind,
               'category', i.category,
               'label', tl.label,
               'what', left(i.what, 200),
               'quote', left(i.quote, 240),
               'source', i.source,
               'is_primary', i.is_primary)
             order by i.call_started_at desc nulls last, i.item_id)
        from (select * from private.lead_item it
               where it.lead_id = v_lead.lead_id and it.source in ('stated', 'confirmed_summary')
               order by it.call_started_at desc nulls last, it.item_id limit 40) as i
        left join private.call c on c.call_id = i.call_id and c.lead_id = i.lead_id
        left join app.taxonomy_label tl on tl.code = i.category), '[]'::jsonb),
    'promises', coalesce((
      select jsonb_agg(jsonb_build_object(
               'promise_key', p.promise_key,
               'made_by', p.made_by,
               'what', left(p.what, 200),
               'due', private.promise_due(p.due_on, p.made_on),
               'state', p.state,
               'mark', pm.mark,
               'call_id', p.call_id,
               'call_no', p.call_no)
             order by p.rk)
        from (select pp.*, row_number() over (order by (pp.state = 'open') desc, pp.made_on desc,
                                              pp.promise_key) as rk
                from private.promise pp where pp.lead_id = v_lead.lead_id) as p
        left join private.promise_mark pm on pm.lead_id = p.lead_id and pm.promise_key = p.promise_key
       where p.rk <= 15), '[]'::jsonb),
    'exchanges', coalesce((
      select jsonb_agg(jsonb_build_object(
               'objection_theme', x.objection_theme,
               'label', tl.label,
               'lead_quote', left(x.lead_quote, 240),
               'advisor_reply_summary', left(x.advisor_reply_summary, 300),
               'outcome', x.outcome,
               'call_id', x.call_id,
               'call_no', x.call_no)
             order by x.started_at desc nulls last, x.exchange_id desc)
        from (select ox.*, c.started_at, c.call_no
                from private.objection_exchange ox
                left join private.call c on c.call_id = ox.call_id and c.lead_id = ox.lead_id
               where ox.lead_id = v_lead.lead_id
               order by c.started_at desc nulls last, ox.exchange_id desc
               limit 10) as x
        left join app.taxonomy_label tl on tl.code = x.objection_theme), '[]'::jsonb),
    'not_enrolled', case when v_ne is not null then jsonb_build_object(
      'state', v_ne ->> 'state',
      'side', v_ne #>> '{assessment,side}',
      'lead_reason', v_ne #> '{assessment,lead_reason}',
      'advisor_reason', v_ne #> '{assessment,advisor_reason}',
      'reasoning', left(v_ne #>> '{assessment,reasoning}', 500),
      'confidence', v_ne #>> '{assessment,confidence}',
      'stale', v_ne #> '{assessment,stale}',
      'advisor_factors', coalesce((
        select jsonb_agg(jsonb_build_object(
                 'category', f ->> 'category',
                 'label', f ->> 'label',
                 'what', left(f ->> 'what', 200),
                 'call_id', f ->> 'call_id',
                 'call_no', f -> 'call_no',
                 'call_started_at', f -> 'call_started_at')
               order by e.n)
          from jsonb_array_elements(case when jsonb_typeof(v_ne -> 'advisor_factors') = 'array'
                                         then v_ne -> 'advisor_factors' else '[]'::jsonb end)
               with ordinality as e (f, n)
         where e.n <= 6), '[]'::jsonb)) end,
    'skill_gaps', jsonb_build_object(
      'agreement', v_gaps ->> 'agreement',
      'gaps', coalesce((
        select jsonb_agg(jsonb_build_object(
                 'status', g ->> 'status',
                 'category', g ->> 'category',
                 'label', tl.label,
                 'source', g #>> '{item,source}',
                 'what', left(g #>> '{item,what}', 200))
               order by e.n)
          from jsonb_array_elements(case when jsonb_typeof(v_gaps -> 'gaps') = 'array'
                                         then v_gaps -> 'gaps' else '[]'::jsonb end)
               with ordinality as e (g, n)
          left join app.taxonomy_label tl on tl.code = g ->> 'category'
         where e.n <= 6), '[]'::jsonb)),
    'dials', jsonb_build_object(
      'listed', v_dials -> 'listed',
      'last_dial_at', v_dials #> '{rows,0,started_at}',
      'dialled_7d', (select count(*) from jsonb_array_elements(v_dials -> 'rows') as d (r)
                      where (r ->> 'started_at')::timestamptz >= v_now - interval '7 days'),
      'connected_7d', (select count(*) from jsonb_array_elements(v_dials -> 'rows') as d (r)
                        where (r ->> 'started_at')::timestamptz >= v_now - interval '7 days'
                          and (r -> 'connected') = 'true'::jsonb)),
    'activity', coalesce((
      select jsonb_agg(jsonb_build_object(
               'kind', a.kind,
               'occurred_at', a.occurred_at,
               -- an owner change's title can name people; it is left out
               'title', case when a.kind = 'owner_change' then null else left(a.title, 200) end)
             order by a.occurred_at desc, a.source desc, a.source_id desc)
        from (select * from private.activity_event ev
               where ev.lead_id = v_lead.lead_id and ev.kind in ('status_change', 'owner_change', 'persona_change')
               order by ev.occurred_at desc, ev.source desc, ev.source_id desc limit 8) as a), '[]'::jsonb),
    'playbook', jsonb_build_object(
      'persona_code', v_pc,
      'best_fit', v_best,
      'how_to_sell', coalesce((
        select jsonb_agg(left(h #>> '{}', 400) order by e.n)
          from app.persona p
         cross join lateral jsonb_array_elements(p.how_to_sell) with ordinality as e (h, n)
         where p.pid = v_pc and jsonb_typeof(h) = 'string' and e.n <= 5), '[]'::jsonb),
      'discovery_questions', coalesce((
        select jsonb_agg(left(h #>> '{}', 400) order by e.n)
          from app.persona p
         cross join lateral jsonb_array_elements(p.discovery_questions) with ordinality as e (h, n)
         where p.pid = v_pc and jsonb_typeof(h) = 'string' and e.n <= 5), '[]'::jsonb),
      'confirm_by_asking', (select left(p.confirm_by_asking, 400) from app.persona p where p.pid = v_pc),
      'snippets', coalesce((
        select jsonb_agg(jsonb_build_object(
                 'snippet_id', s.snippet_id,
                 'trigger_kind', s.trigger_kind,
                 'trigger_code', s.trigger_code,
                 'trigger_label', tl.label,
                 'text', left(s.text, 400),
                 'facts', coalesce((
                   select jsonb_agg(jsonb_build_object('fact_id', f.fact_id, 'topic', f.topic,
                                                       'text', left(f.text, 300)) order by f.fact_id)
                     from app.program_fact f
                    where f.fact_id = any (s.fact_ids) and f.approved_at is not null
                      and f.valid_from <= now() and (f.valid_to is null or f.valid_to > now())), '[]'::jsonb))
               order by s.rk)
          from (select ps.*, row_number() over (order by (ps.pid is not null) desc, ps.snippet_id) as rk
                  from app.playbook_snippet ps
                 where ps.active and ps.approved_at is not null
                   and (ps.pid is null or ps.pid = v_pc)
                   and (ps.trigger_kind, ps.trigger_code) in (
                         select it.kind, it.category from private.lead_item it
                          where it.lead_id = v_lead.lead_id and it.category is not null
                            and it.source in ('stated', 'confirmed_summary')
                         union
                         select 'objection', ox.objection_theme from private.objection_exchange ox
                          where ox.lead_id = v_lead.lead_id)) as s
          left join app.taxonomy_label tl on tl.code = s.trigger_code
         where s.rk <= 4), '[]'::jsonb),
      'approaches', coalesce((
        select jsonb_agg(jsonb_build_object(
                 'objection_theme', a.objection_theme,
                 'theme_label', tt.label,
                 'approach_code', a.approach_code,
                 'approach_label', ta.label,
                 'leads', a.leads,
                 'rate', a.rate)
               order by a.leads desc, a.objection_theme, a.approach_code)
          from (select st.* from app.approach_stat st
                 where st.pid = v_pc and st.gate_passed
                   and st.as_of = (select max(m.as_of) from app.approach_stat m where m.pid = v_pc)
                 order by st.leads desc, st.objection_theme, st.approach_code limit 5) as a
          left join app.taxonomy_label tt on tt.code = a.objection_theme
          left join app.taxonomy_label ta on ta.code = a.approach_code), '[]'::jsonb)),
    'turns', coalesce((
      select jsonb_agg(jsonb_build_object('question', t.question, 'answer', left(t.answer ->> 'text', 600))
                       order by t.request_id)
        from (select q.request_id, q.question, q.answer
                from private.chat_request q
               where q.user_id = v_row.user_id and q.lead_id = v_row.lead_id
                 and q.state = 'done' and q.request_id < v_row.request_id
               order by q.request_id desc
               limit v_turns) as t), '[]'::jsonb));
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_group: the group figures, a separate and optional call
-- ---------------------------------------------------------------------------
-- Same fence and access re-check as worker.chat_context (null when the fence is lost;
-- {"refused": reason} after refusing the request). p_opts: {"min": 20 to 500, default 30;
-- "cell": 5 to 100, default 10}. Returns private.chat_cohort's group or null; while the flag
-- chat_peer_replies is true and a group exists, it also carries peer_replies
-- (private.chat_peer_replies). With the flag false there is no peer_replies key.
create function worker.chat_group(p_request_id bigint, p_worker_id text, p_opts jsonb)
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
  v_group jsonb;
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

  v_group := private.chat_cohort(v_lead.lead_id, v_min, v_cell);
  if v_group is not null
     and exists (select 1 from private.app_flag f where f.name = 'chat_peer_replies' and f.value = 'true'::jsonb) then
    v_group := v_group || jsonb_build_object(
      'peer_replies', private.chat_peer_replies(v_lead.lead_id, v_group -> 'basis', v_cell));
  end if;
  return v_group;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_heartbeat: extend the lease, record progress
-- ---------------------------------------------------------------------------
-- p_lease_s 30 to 600; p_progress null or reading, asking, checking (progress_at moves with it);
-- p_detail null or an object of at most 512 bytes. Returns {held, cancel_requested}; held false
-- when the fence is lost. cancel_requested is always false (there is no cancel).
create function worker.chat_heartbeat(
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
  if p_progress is not null and p_progress not in ('reading', 'asking', 'checking') then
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
-- worker.chat_finish: the end of one request
-- ---------------------------------------------------------------------------
-- p_state done (p_answer an object of at most 16 KB, p_fail_reason null) or failed (p_fail_reason
-- a code, p_answer null). p_run null or an object of at most 1 KB: model, prompt_version, seconds,
-- input_tokens, cached_input_tokens, output_tokens, reasoning_tokens, context_chars, prompt_chars,
-- ran_model, checks. Fenced. Sets the state, progress finished, finished_at, answer, run; the
-- question becomes '[withheld]' when the worker never masked it. Adds the run's tokens and
-- seconds, ran (when run.ran_model is true) and failed to chat_usage, ran to the asker's
-- chat_user_day, and writes the access log (chat_answer: the asker, their app_user role, the lead,
-- {request_id, state, fail_reason, citations, coverage}). Returns whether the fence held.
create function worker.chat_finish(
  p_request_id bigint,
  p_worker_id text,
  p_state text,
  p_answer jsonb,
  p_fail_reason text,
  p_run jsonb)
returns boolean
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_run    jsonb;
  v_row    private.chat_request%rowtype;
  v_ran    boolean;
  v_today  date;
  v_role   text;
begin
  if p_state is null or p_state not in ('done', 'failed') then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_state';
  end if;
  if p_state = 'done' and (p_answer is null or jsonb_typeof(p_answer) is distinct from 'object'
                           or pg_column_size(p_answer) > 16384 or p_fail_reason is not null) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_answer';
  end if;
  if p_state = 'failed' and (p_fail_reason is null or p_fail_reason !~ '^[a-z][a-z0-9_]{0,39}$'
                             or p_answer is not null) then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_fail_reason';
  end if;
  v_run := coalesce(p_run, '{}'::jsonb);
  if jsonb_typeof(v_run) is distinct from 'object' or pg_column_size(v_run) > 1024 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_run';
  end if;

  update private.chat_request r
     set state = p_state, progress = 'finished', progress_at = now(), finished_at = now(),
         answer = case when p_state = 'done' then p_answer end,
         fail_reason = case when p_state = 'failed' then p_fail_reason end,
         run = v_run,
         question = case when r.question_masked then r.question else '[withheld]' end
   where r.request_id = p_request_id and r.state = 'running' and r.worker_id = p_worker_id
  returning r.* into v_row;
  if not found then
    return false;
  end if;

  v_ran := (v_run -> 'ran_model') = 'true'::jsonb;
  v_today := private.today_ist();
  insert into private.chat_usage as u (day, ran, failed, input_tokens, cached_input_tokens, output_tokens,
                                       reasoning_tokens, seconds)
  values (v_today,
          case when v_ran then 1 else 0 end,
          case when p_state = 'failed' then 1 else 0 end,
          case when jsonb_typeof(v_run -> 'input_tokens') = 'number' and (v_run ->> 'input_tokens') ~ '^[0-9]{1,15}$'
               then (v_run ->> 'input_tokens')::bigint else 0 end,
          case when jsonb_typeof(v_run -> 'cached_input_tokens') = 'number'
                    and (v_run ->> 'cached_input_tokens') ~ '^[0-9]{1,15}$'
               then (v_run ->> 'cached_input_tokens')::bigint else 0 end,
          case when jsonb_typeof(v_run -> 'output_tokens') = 'number' and (v_run ->> 'output_tokens') ~ '^[0-9]{1,15}$'
               then (v_run ->> 'output_tokens')::bigint else 0 end,
          case when jsonb_typeof(v_run -> 'reasoning_tokens') = 'number'
                    and (v_run ->> 'reasoning_tokens') ~ '^[0-9]{1,15}$'
               then (v_run ->> 'reasoning_tokens')::bigint else 0 end,
          case when jsonb_typeof(v_run -> 'seconds') = 'number' and (v_run ->> 'seconds') ~ '^[0-9]{1,8}(\.[0-9]+)?$'
               then round((v_run ->> 'seconds')::numeric, 1) else 0 end)
  on conflict (day) do update set
    ran = u.ran + excluded.ran,
    failed = u.failed + excluded.failed,
    input_tokens = u.input_tokens + excluded.input_tokens,
    cached_input_tokens = u.cached_input_tokens + excluded.cached_input_tokens,
    output_tokens = u.output_tokens + excluded.output_tokens,
    reasoning_tokens = u.reasoning_tokens + excluded.reasoning_tokens,
    seconds = u.seconds + excluded.seconds;

  if v_ran then
    insert into private.chat_user_day as d (user_id, day, ran) values (v_row.user_id, v_today, 1)
    on conflict (user_id, day) do update set ran = d.ran + 1;
  end if;

  select u.app_role into v_role from private.app_user u where u.user_id = v_row.user_id;
  insert into private.access_log (user_id, app_role, action, lead_id, filters, rows_returned)
  values (v_row.user_id, coalesce(v_role, 'none'), 'chat_answer', v_row.lead_id,
          jsonb_build_object(
            'request_id', v_row.request_id,
            'state', p_state,
            'fail_reason', v_row.fail_reason,
            'citations', case when jsonb_typeof(p_answer -> 'citations') = 'array'
                              then jsonb_array_length(p_answer -> 'citations') end,
            'coverage', case when jsonb_typeof(p_answer -> 'coverage') = 'string' then p_answer ->> 'coverage' end),
          case when p_state = 'done' then 1 else 0 end);
  return true;
end
$$;

-- ---------------------------------------------------------------------------
-- worker.chat_reclaim: requests whose worker went away
-- ---------------------------------------------------------------------------
-- Running rows whose lease passed become failed with worker_lost (never queued again: the asker
-- has waited, and a second run costs again); queued rows older than 15 minutes become expired.
-- Both withhold an unmasked question and are counted (failed and expired in today's ledger row).
-- A lost row whose progress had reached asking or checking may have called the model, so it is
-- also counted as ran, in chat_usage and in the asker's chat_user_day, on the IST day it was asked:
-- a run that never reported cannot slip past the daily caps. Returns {failed, expired, ran}.
create function worker.chat_reclaim()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_failed  bigint;
  v_expired bigint;
  v_ran     bigint;
begin
  with lost as (
    update private.chat_request r
       set state = 'failed', progress = 'finished', progress_at = now(), finished_at = now(),
           fail_reason = 'worker_lost',
           question = case when r.question_masked then r.question else '[withheld]' end
      from (select q.request_id, q.progress as was from private.chat_request q
             where q.state = 'running' and q.lease_until < now()
               for update) as o
     where r.request_id = o.request_id
    returning r.user_id, (r.asked_at at time zone 'Asia/Kolkata')::date as day, o.was in ('asking', 'checking') as ran
  ),
  per_user as (
    insert into private.chat_user_day as d (user_id, day, ran)
    select l.user_id, l.day, count(*) from lost l where l.ran group by l.user_id, l.day
    on conflict (user_id, day) do update set ran = d.ran + excluded.ran
    returning 1
  ),
  per_day as (
    insert into private.chat_usage as u (day, ran)
    select l.day, count(*) from lost l where l.ran group by l.day
    on conflict (day) do update set ran = u.ran + excluded.ran
    returning 1
  )
  select count(*), count(*) filter (where l.ran) into v_failed, v_ran from lost l;

  update private.chat_request r
     set state = 'expired', progress = 'finished', progress_at = now(), finished_at = now(),
         fail_reason = 'expired',
         question = case when r.question_masked then r.question else '[withheld]' end
   where r.state = 'queued' and r.asked_at < now() - interval '15 minutes';
  get diagnostics v_expired = row_count;

  if v_failed > 0 or v_expired > 0 then
    insert into private.chat_usage as u (day, failed, expired) values (private.today_ist(), v_failed, v_expired)
    on conflict (day) do update set failed = u.failed + excluded.failed, expired = u.expired + excluded.expired;
  end if;
  return jsonb_build_object('failed', v_failed, 'expired', v_expired, 'ran', v_ran);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.prune_chat: retention
-- ---------------------------------------------------------------------------
-- Deletes finished questions asked before the start of the IST day p_keep_days (3 to 90; anything
-- else, null included, raises invalid_argument and deletes nothing) before today, per-user day rows
-- older than 35 days and ledger rows older than 400 days. Never an open question. Returns the counts.
create function worker.prune_chat(p_keep_days integer)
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
  return jsonb_build_object('chat_request', v_request, 'chat_user_day', v_user, 'chat_usage', v_usage);
end
$$;

-- ---------------------------------------------------------------------------
-- api.admin_access_log, recreated: the body of 20261203000700 with the chat actions accepted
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
      'chat_ask', 'chat_answer', 'chat_read', 'chat_clear') then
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

revoke all on function private.chat_mask_grouped_phone(text) from public, anon, authenticated, service_role;
revoke all on function private.chat_mask_basic(text) from public, anon, authenticated, service_role;
revoke all on function private.chat_access(uuid) from public, anon, authenticated, service_role;
revoke all on function private.chat_status(private.access_ctx) from public, anon, authenticated, service_role;
revoke all on function private.chat_turn(private.chat_request) from public, anon, authenticated, service_role;
revoke all on function private.chat_refuse(bigint, text, private.access_ctx)
  from public, anon, authenticated, service_role;
revoke all on function private.chat_peer_ids(text, jsonb, boolean) from public, anon, authenticated, service_role;
revoke all on function private.chat_basis(text, integer) from public, anon, authenticated, service_role;
revoke all on function private.chat_cohort(text, integer, integer) from public, anon, authenticated, service_role;
revoke all on function private.chat_peer_replies(text, jsonb, integer) from public, anon, authenticated, service_role;

revoke all on function api.chat_open(text, bigint) from public, anon, authenticated, service_role;
revoke all on function api.chat_ask(text, text, uuid) from public, anon, authenticated, service_role;
revoke all on function api.chat_poll(bigint) from public, anon, authenticated, service_role;
grant execute on function api.chat_open(text, bigint) to authenticated;
grant execute on function api.chat_ask(text, text, uuid) to authenticated;
grant execute on function api.chat_poll(bigint) to authenticated;
revoke all on function api.chat_clear(text) from public, anon, authenticated, service_role;
grant execute on function api.chat_clear(text) to authenticated;

revoke all on function worker.chat_claim(text, integer, integer) from public, anon, authenticated, service_role;
revoke all on function worker.chat_set_question(bigint, text, text) from public, anon, authenticated, service_role;
revoke all on function worker.chat_context(bigint, text, jsonb) from public, anon, authenticated, service_role;
revoke all on function worker.chat_group(bigint, text, jsonb) from public, anon, authenticated, service_role;
revoke all on function worker.chat_heartbeat(bigint, text, integer, text, jsonb)
  from public, anon, authenticated, service_role;
revoke all on function worker.chat_finish(bigint, text, text, jsonb, text, jsonb)
  from public, anon, authenticated, service_role;
revoke all on function worker.chat_reclaim() from public, anon, authenticated, service_role;
revoke all on function worker.prune_chat(integer) from public, anon, authenticated, service_role;
grant execute on function worker.chat_claim(text, integer, integer) to hub_worker;
grant execute on function worker.chat_set_question(bigint, text, text) to hub_worker;
grant execute on function worker.chat_context(bigint, text, jsonb) to hub_worker;
grant execute on function worker.chat_group(bigint, text, jsonb) to hub_worker;
grant execute on function worker.chat_heartbeat(bigint, text, integer, text, jsonb) to hub_worker;
grant execute on function worker.chat_finish(bigint, text, text, jsonb, text, jsonb) to hub_worker;
grant execute on function worker.chat_reclaim() to hub_worker;
grant execute on function worker.prune_chat(integer) to hub_worker;

reset role;
