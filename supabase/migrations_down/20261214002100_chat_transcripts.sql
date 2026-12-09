-- Down for 20261214002100_chat_transcripts: drops the transcript store (its three tables and their
-- rows), the group cache, the new worker functions and helpers, the flag chat_transcripts and the
-- new ledger columns; restores private.chat_status, worker.chat_heartbeat, worker.chat_group and
-- worker.prune_chat as 20261213002000 left them, and the progress check without the two new steps
-- (a question at one of them goes back to reading first). Chat turns and audit rows stay.

set role hub_api;

update private.chat_request set progress = 'reading' where progress in ('fetching', 'transcripts');

drop function if exists worker.chat_tx_plan(bigint, text, jsonb);
drop function if exists worker.chat_tx_put(bigint, text, uuid, jsonb);
drop function if exists worker.chat_tx_fill_done(bigint, text, uuid, jsonb);
drop function if exists worker.chat_transcript(bigint, text, jsonb);
drop function if exists worker.chat_tx_handoff_want(jsonb);
drop function if exists worker.chat_tx_handoff_put(jsonb);
drop function if exists worker.prune_chat_tx(text);
drop function if exists worker.chat_tx_stats();

-- private.chat_status as in 20261213002000 (without the key transcripts)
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

-- worker.chat_heartbeat as in 20261213002000 (reading, asking, checking)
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

-- worker.chat_group as in 20261213002000 (no cache)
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

-- worker.prune_chat as in 20261213002000 (no cache)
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

drop function if exists private.chat_tx_store_call(text, jsonb, text);
drop function if exists private.chat_tx_check_call(text, jsonb);
drop function if exists private.chat_tx_make_room(text, bigint);
drop function if exists private.chat_tx_evict(text, bigint);
drop function if exists private.chat_tx_sync_lead(text);
drop function if exists private.chat_tx_note_miss(text, text, text, timestamptz);
drop function if exists private.chat_recheck(bigint, text);
drop function if exists private.chat_tx_db_bytes();
drop function if exists private.chat_tx_conf();
drop function if exists private.chat_tx_int(jsonb, bigint, bigint);

drop table if exists private.chat_tx_call;
drop table if exists private.chat_tx_miss;
drop table if exists private.chat_tx_lead;
drop trigger if exists chat_group_cache_erasure on private.erasure_suppression;
drop trigger if exists chat_group_cache_lead_removed on private.lead;
drop trigger if exists chat_group_cache_lead_deleted on private.lead;
drop function if exists private.chat_group_cache_clear();
drop table if exists private.chat_group_cache;
drop table if exists private.chat_group_cache_reset;

alter table private.chat_request drop constraint chat_request_progress_check;
alter table private.chat_request add constraint chat_request_progress_check check (progress in
  ('queued', 'reading', 'asking', 'checking', 'finished'));

-- the worker's ledger view as 20261213002000 made it: dropped, the columns removed, made again
drop view if exists worker.chat_usage;
alter table private.chat_usage
  drop column if exists tx_fills,
  drop column if exists tx_fill_failed,
  drop column if exists tx_bq_bytes,
  drop column if exists tx_handoff,
  drop column if exists tx_evicted;
alter table private.chat_user_day drop column if exists fills;
create view worker.chat_usage as select * from private.chat_usage;
revoke all on worker.chat_usage from public, anon, authenticated, service_role;
grant select on worker.chat_usage to hub_worker;

delete from private.app_flag where name = 'chat_transcripts';

reset role;
