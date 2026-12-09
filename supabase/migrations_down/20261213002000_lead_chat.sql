-- Down for 20261213002000_lead_chat: drops the chat functions, the worker's ledger view and the
-- three chat tables (their rows go with them), the chat rate-limit actions and their counters, and
-- the two chat flags and the worker's chat status row; restores the earlier rate-limit check and api.admin_access_log's action list.
-- The access-log check goes back to the earlier actions NOT VALID, so audit rows of the chat
-- actions already written stay where they are.

set role hub_api;

drop function if exists api.chat_open(text, bigint);
drop function if exists api.chat_ask(text, text, uuid);
drop function if exists api.chat_poll(bigint);
drop function if exists api.chat_clear(text);

drop function if exists worker.chat_claim(text, integer, integer);
drop function if exists worker.chat_set_question(bigint, text, text);
drop function if exists worker.chat_context(bigint, text, jsonb);
drop function if exists worker.chat_group(bigint, text, jsonb);
drop function if exists worker.chat_heartbeat(bigint, text, integer, text, jsonb);
drop function if exists worker.chat_finish(bigint, text, text, jsonb, text, jsonb);
drop function if exists worker.chat_reclaim();
drop function if exists worker.prune_chat(integer);

drop function if exists private.chat_peer_replies(text, jsonb, integer);
drop function if exists private.chat_cohort(text, integer, integer);
drop function if exists private.chat_basis(text, integer);
drop function if exists private.chat_peer_ids(text, jsonb, boolean);
drop function if exists private.chat_refuse(bigint, text, private.access_ctx);
drop function if exists private.chat_turn(private.chat_request);
drop function if exists private.chat_status(private.access_ctx);
drop function if exists private.chat_access(uuid);
drop function if exists private.chat_mask_basic(text);
drop function if exists private.chat_mask_grouped_phone(text);

drop view if exists worker.chat_usage;
drop table if exists private.chat_user_day;
drop table if exists private.chat_usage;
drop table if exists private.chat_request;

delete from private.app_flag where name in ('chat_roles', 'chat_peer_replies');
-- the worker's chat status row would otherwise stay on the Ops page as a stale entry
delete from private.sync_state where lane = 'analysis' and source = 'chat';

delete from private.rate_counter where action in ('chat', 'chat_poll', 'chat_read');
delete from private.rate_limit where action in ('chat', 'chat_poll', 'chat_read');
alter table private.rate_limit drop constraint rate_limit_action_check;
alter table private.rate_limit add constraint rate_limit_action_check check (action in
  ('list', 'search', 'home', 'open', 'calls', 'mark', 'fresh', 'admin', 'me', 'options', 'persona'));

alter table private.access_log drop constraint access_log_action_check;
alter table private.access_log add constraint access_log_action_check check (action in
  ('list', 'search', 'open_lead', 'lead_activity', 'call_card', 'mark_promise', 'export', 'signin',
   'admin')) not valid;

-- api.admin_access_log as in 20261203000700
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
     ('list', 'search', 'open_lead', 'lead_activity', 'call_card', 'mark_promise', 'export', 'signin', 'admin') then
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

reset role;
