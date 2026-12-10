-- Today's call list and the pre-call brief. Read-time SQL over stored rows: no model run, no worker
-- change for the list itself.
--
--   private.lead_signal       one row per analysed lead: the facts of its latest analysed call that
--                             live inside that call's JSON card (the callback date the lead asked
--                             for, whether the lead asked for a discount), so the list never reads
--                             JSON for thousands of leads. Filled by a trigger after insert or update
--                             on private.call_analysis; a row is replaced only by a call that started
--                             at or after the stored one, so re-analysing an older call never
--                             overwrites a newer one. A card without the keys gives null and false.
--                             Filled once here from the latest analysed call of each lead.
--   private.call_list_done    the "Called" tick: one row per user, lead and IST day. A ticked lead
--                             leaves that person's list at once and returns the next day if the
--                             rules still put it there. worker.prune_call_list() deletes rows older
--                             than 7 days (a new nightly step: the worker must call it, guarded as
--                             the chat steps are: ok, absent, failed).
--   private.call_list_rows    the ranking rules in one place, for one or more advisors (owners):
--                             who is on the list, the five groups in order (promise, callback,
--                             signal, new, cold), the order inside each group, the reason code and
--                             its facts. A lead that connected today, or that the owner ticked
--                             today, is not on it; a lead dialled today without connecting goes to
--                             the bottom of its group; ties break on the lead id.
--   api.call_list             one advisor's list (the caller's own by default): the first 12 rows,
--                             or up to 200 with p_all, the total, and how many were called today.
--   api.call_list_team        one row per advisor in scope with the counts and the top reason;
--                             leadership and admin name a pod.
--   api.lead_brief            the five lines of the pre-call brief for one lead in scope. From other
--                             leads it returns at most counts of leads, an approved playbook line,
--                             or one advisor reply summary (flag brief_peer_replies, seeded false:
--                             see private.brief_summary_ok).
--   api.call_list_mark        sets or clears the caller's "Called" tick on a lead they own, for today.
--
-- Rate limits and access log: call_list and call_list_team count against 'list' and log one 'list'
-- row per user, function and target (filters {fn, pa} or {fn, pod}) per IST day, not one per read,
-- because the app re-reads them in the background; lead_brief counts against 'open' and logs
-- 'open_lead' with filters {view: "brief"} on every read; call_list_mark counts against 'mark' and
-- logs 'list' with filters {fn: "call_list_mark", done} on every call. No new action value, no
-- change to the access log's check.
--
-- One index is added besides the two new primary keys: lead_enrolled_idx, a partial index on the
-- enrolled leads (a few per cent of the rows), because without it every brief of a lead with an
-- objection scanned every lead to find the enrolled leads like it (the load test's largest cost of
-- the brief). The list itself uses the existing owner, promise, persona and signal keys.
-- Functions as every other: security definer
-- (api, the trigger and the worker function) as hub_api with an empty search path, execute on the
-- api functions for authenticated only, nothing for the private ones, the worker function for
-- hub_worker only.

set role hub_api;

-- ---------------------------------------------------------------------------
-- Tables
-- ---------------------------------------------------------------------------

create table private.lead_signal (
  lead_id      text primary key references private.lead (lead_id) on delete cascade,
  last_call_id text not null check (length(last_call_id) between 1 and 64),
  last_call_at timestamptz not null,
  callback_on  date,
  discount_ask boolean not null default false,
  analysed_at  timestamptz not null
);
alter table private.lead_signal enable row level security;
revoke all on private.lead_signal from public, anon, authenticated, service_role;

comment on table private.lead_signal is
  'Facts of the latest analysed call of each lead, copied out of the call card by a trigger on '
  'private.call_analysis: the callback date the lead asked for and whether the lead asked for a '
  'discount. Read by the call list.';

create table private.call_list_done (
  user_id uuid not null,
  lead_id text not null references private.lead (lead_id) on delete cascade,
  day     date not null,
  done_at timestamptz not null default now(),
  primary key (user_id, lead_id, day)
);
alter table private.call_list_done enable row level security;
revoke all on private.call_list_done from public, anon, authenticated, service_role;

comment on table private.call_list_done is
  'The "Called" tick of the call list: one row per user, lead and IST day. Pruned after 7 days by '
  'worker.prune_call_list.';

-- The enrolled leads (a few per cent of all), for the brief's group of enrolled leads like this one
-- (private.brief_group). Without it every brief of a lead with an objection scanned every lead:
-- about 12 ms at 40,000 invented leads, the largest part of the brief's time (load test). Its
-- predicate columns make an update that changes stage or enrolled a non-HOT update; those are rare.
create index lead_enrolled_idx on private.lead (lead_id) where enrolled or stage = 'enrolled';

-- The reply summaries in the brief, read on every call. Seeded OFF: a summary is the only text from
-- another lead the brief could show, and SQL cannot find a person's or a place's name in it (the
-- lead chat runs every summary through the worker's masker first). Keep it off until summaries are
-- vetted by that masker; private.brief_summary_ok removes what SQL can detect.
insert into private.app_flag (name, value) values ('brief_peer_replies', 'false'::jsonb)
on conflict (name) do nothing;

-- ---------------------------------------------------------------------------
-- Small helpers
-- ---------------------------------------------------------------------------

-- A JSON string 'YYYY-MM-DD' as a date; anything else (or an impossible date) gives null.
create function private.json_date(p jsonb)
returns date
language plpgsql
immutable
set search_path = ''
as $$
begin
  if p is null or jsonb_typeof(p) is distinct from 'string'
     or (p #>> '{}') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' then
    return null;
  end if;
  return (p #>> '{}')::date;
exception when others then
  return null;
end
$$;

-- Text with runs of white space made one space, cut to at most p_max characters at a word with an
-- ellipsis when anything was cut (inside a word only when the first word alone is too long).
create function private.cut_at_word(p_text text, p_max integer)
returns text
language plpgsql
immutable
set search_path = ''
as $$
declare
  v_t text;
  v_c text;
begin
  if p_text is null then
    return null;
  end if;
  v_t := btrim(regexp_replace(p_text, '\s+', ' ', 'g'));
  if v_t = '' then
    return null;
  end if;
  if length(v_t) <= p_max then
    return v_t;
  end if;
  v_c := left(v_t, p_max - 1);
  if substr(v_t, p_max, 1) <> ' ' then
    v_c := regexp_replace(v_c, '\s+\S*$', '');
  end if;
  v_c := regexp_replace(v_c, '[\s,;:.!?-]+$', '');
  if v_c = '' then
    v_c := left(v_t, p_max - 1);
  end if;
  return v_c || chr(8230);
end
$$;

-- A reply summary the brief may show: not empty, and none of what the lead chat's own check drops
-- that SQL can see: a digit (any script), a percent sign, a currency sign or word, an amount word, a
-- spelled-out number or an ordinal word, a month or weekday name (full or short), today, tomorrow,
-- yesterday or tonight, an '@', or a link. It does NOT find names of people or places: that needs
-- the worker's masker, so the flag brief_peer_replies stays off until summaries are vetted by it.
-- Conservative on purpose: a clean summary that uses such a word is simply not shown.
create function private.brief_summary_ok(p_text text)
returns boolean
language sql
immutable
as $$
  select p_text is not null
     and btrim(p_text) <> ''
     -- Devanagari digits listed too: [[:digit:]] is ASCII only under the C locale
     and p_text !~ ('[0-9[:digit:]%@$' || chr(2406) || '-' || chr(2415) || chr(8377) || chr(8364) || chr(163)
                    || chr(165) || ']')
     and p_text !~* '(https?://|\mwww\.|\m[a-z0-9-]+\.(com|in|org|net|io|co|ai|app|me|info|biz)\M)'
     and p_text !~* ('\m(rs|inr|usd|eur|gbp|rupees?|paise|paisa|dollars?|euros?|pounds?|lpa|k|lakhs?|lacs?'
                     '|crores?|cr|hundreds?|thousands?|millions?|billions?|percent|dozens?|half)\M')
     and p_text !~* ('\m(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen'
                     '|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy'
                     '|eighty|ninety)\M')
     and p_text !~* ('\m(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth'
                     '|thirteenth|fourteenth|fifteenth|sixteenth|seventeenth|eighteenth|nineteenth|twentieth'
                     '|thirtieth|fortieth|fiftieth|sixtieth|seventieth|eightieth|ninetieth|hundredth|thousandth)\M')
     and p_text !~* ('\m(january|february|march|april|june|july|august|september|october|november|december'
                     '|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec|monday|tuesday|wednesday|thursday'
                     '|friday|saturday|sunday|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun|today|tomorrow'
                     '|yesterday|tonight)\M')
$$;

-- The next facts refresh: the first time of the worker's recorded facts schedule (sync_state facts /
-- schedule, detail.times, IST HH:MM) after now, today or else tomorrow. Null without a schedule.
create function private.next_facts_refresh()
returns timestamptz
language sql
stable
as $$
  with t as (
    select case when jsonb_typeof(e.x) = 'string' and (e.x #>> '{}') ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'
                then (e.x #>> '{}')::time end as at
      from private.sync_state s
      cross join lateral jsonb_array_elements(
        case when jsonb_typeof(s.detail -> 'times') = 'array' then s.detail -> 'times' else '[]'::jsonb end) as e (x)
     where s.lane = 'facts' and s.source = 'schedule'
  ),
  n as (
    select private.now_ist() as now_at, private.today_ist() as today
  )
  select coalesce(
           (select min(n.today + t.at) from t, n where t.at is not null and n.today + t.at > n.now_at),
           (select min(n.today + 1 + t.at) from t, n where t.at is not null))
         at time zone 'Asia/Kolkata'
$$;

-- One 'list' access-log row per user, function and target (p_filters: {fn, pa} or {fn, pod}) per
-- IST day: the lists are re-read in the background every few minutes, and a row per read would
-- fill the database with identical rows. The check reads only the caller's own rows since the
-- start of today (access_log_user_at_idx); rows_returned is that of the first read of the day.
create function private.log_list_once(v private.access_ctx, p_filters jsonb, p_rows integer)
returns void
language plpgsql
volatile
set search_path = ''
as $$
begin
  if exists (
    select 1
      from private.access_log a
     where a.user_id = v.user_id
       and a.at >= (private.today_ist()::timestamp at time zone 'Asia/Kolkata')
       and a.action = 'list'
       and a.filters = p_filters) then
    return;
  end if;
  perform private.log_access(v, 'list', null, p_filters, p_rows);
end
$$;

-- ---------------------------------------------------------------------------
-- private.lead_signal: the trigger and the one-time fill
-- ---------------------------------------------------------------------------
-- Keyed on the analysed call's start: a call whose started_at is corrected later is not re-keyed
-- until it is analysed again, and a deleted analysis leaves the row (no path deletes one today).

create function private.lead_signal_from_analysis()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_at timestamptz;
begin
  select c.started_at into v_at from private.call c where c.call_id = new.call_id;
  if v_at is null then
    return null;
  end if;
  insert into private.lead_signal as s (lead_id, last_call_id, last_call_at, callback_on, discount_ask, analysed_at)
  values (new.lead_id, new.call_id, v_at,
          private.json_date(new.card -> 'next_step' -> 'callback_on'),
          case when jsonb_typeof(new.card -> 'price' -> 'discount_asks') = 'array'
               then jsonb_array_length(new.card -> 'price' -> 'discount_asks') > 0 else false end,
          new.created_at)
  on conflict (lead_id) do update set
    last_call_id = excluded.last_call_id,
    last_call_at = excluded.last_call_at,
    callback_on = excluded.callback_on,
    discount_ask = excluded.discount_ask,
    analysed_at = excluded.analysed_at
  where excluded.last_call_at >= s.last_call_at;
  return null;
end
$$;

create trigger call_analysis_lead_signal
  after insert or update on private.call_analysis
  for each row execute function private.lead_signal_from_analysis();

insert into private.lead_signal (lead_id, last_call_id, last_call_at, callback_on, discount_ask, analysed_at)
select distinct on (ca.lead_id)
       ca.lead_id, ca.call_id, c.started_at,
       private.json_date(ca.card -> 'next_step' -> 'callback_on'),
       case when jsonb_typeof(ca.card -> 'price' -> 'discount_asks') = 'array'
            then jsonb_array_length(ca.card -> 'price' -> 'discount_asks') > 0 else false end,
       ca.created_at
  from private.call_analysis ca
  join private.call c on c.call_id = ca.call_id
 order by ca.lead_id, c.started_at desc, ca.created_at desc, ca.version desc;

-- ---------------------------------------------------------------------------
-- The ranking rules, in one place
-- ---------------------------------------------------------------------------
-- The list of each owner in p_pas as the caller (v) sees it, rank 1 first. On it: leads in scope
-- owned by that person, status Discovery call done, Follow up or Interested, not enrolled, CRM
-- stage not Lost, Archived or Enrolled, not parked as "call later" before the re-contact date; not
-- connected today and not ticked "Called" today by the owner. The first rule that fits gives the
-- group and the reason:
--   1 promise   the open, unmarked promise due first (stated date, else 2 working days after it
--               was made) is due today or overdue: oldest due first, the advisor's own before the
--               lead's on the same day
--   2 callback  the callback date the lead asked for on the latest analysed call is today or in
--               the last 7 days; or the CRM follow-up date, or a "call later" lead's re-contact
--               date, is today or in the last 14 days; each only while no call has connected on
--               or after that date (an older or answered date falls through to the rules below):
--               earliest date first
--   3 signal    CRM stage ready to enrol, or a discount asked for on the latest analysed call in
--               the last 7 days: most recent call first
--   4 new       never dialled: newest entry date first
--   5 cold      last connected call 3 to 14 days ago (not "call later"): Interested, then Follow up,
--               then Discovery call done, fewest days first
-- Inside a group a lead dialled today without connecting goes to the bottom; ties on the lead id.
-- p_pod, when not null, keeps only the leads of that pod (leadership's team table for one pod).
create function private.call_list_rows(v private.access_ctx, p_today date, p_pas bigint[], p_pod text)
returns table (owner_person_id bigint, pos integer, lead_id text, grp text, reason text, facts jsonb,
               persona_code text, persona_suggested text, status_bucket text, last_connected_at timestamptz)
language sql
stable
as $$
  with cand as materialized (
    select l.lead_id, l.owner_person_id, l.status_bucket, l.stage, l.n_attempts, l.entry_date,
           l.followup_on, l.recontact_on, l.last_connected_at, l.last_attempt_at,
           (l.last_connected_at at time zone 'Asia/Kolkata')::date as lcd,
           (l.last_attempt_at at time zone 'Asia/Kolkata')::date as lad
      from private.lead l
     where l.owner_person_id = any (p_pas)
       and l.status_bucket in ('dcd', 'fu', 'int')
       and (p_pod is null or l.pod = p_pod)
       and private.in_scope(l, v)
       and not l.enrolled
       and l.stage not in ('lost', 'archived', 'enrolled')
       and not (l.stage = 'later' and coalesce(l.recontact_on > p_today, false))
  ),
  -- the owner's ticks: by the users whose email is the owner's (as private.current_access resolves
  -- the person of a user on every call)
  done as (
    select distinct pe.person_id, d.lead_id
      from private.person pe
      join private.app_user u on u.email = pe.email
      join private.call_list_done d on d.user_id = u.user_id
     where pe.person_id = any (p_pas) and d.day = p_today
  ),
  live as materialized (
    select c.*
      from cand c
     where c.lcd is distinct from p_today
       and not exists (select 1 from done d where d.person_id = c.owner_person_id and d.lead_id = c.lead_id)
  ),
  open_p as (
    select p.lead_id, p.made_by, p.what, p.due_on, p.made_on, p.promise_key
      from live c
      join private.promise p on p.lead_id = c.lead_id
     where p.state = 'open'
       and not exists (
         select 1 from private.promise_mark m where m.lead_id = p.lead_id and m.promise_key = p.promise_key)
  ),
  default_due as (
    select d.made_on, private.add_working_days(d.made_on, 2) as due
      from (select distinct o.made_on from open_p o where o.due_on is null) as d
  ),
  first_p as (
    select distinct on (o.lead_id) o.lead_id, o.made_by, o.what, coalesce(o.due_on, dd.due) as due
      from open_p o
      left join default_due dd on o.due_on is null and dd.made_on = o.made_on
     order by o.lead_id, coalesce(o.due_on, dd.due), o.made_by = 'lead', o.promise_key
  ),
  cls as (
    select c.lead_id, c.owner_person_id, c.status_bucket, c.stage, c.entry_date, c.lcd,
           c.last_connected_at, c.last_attempt_at,
           lp.persona_code, lp.persona_suggested,
           fp.made_by, fp.what, fp.due,
           cb.on_date as cb_on, cb.kind as cb_kind,
           s.last_call_at,
           coalesce(c.lad = p_today, false) as tried,
           case
             when fp.due <= p_today then 1
             when cb.on_date is not null then 2
             when c.stage = 'rte' then 3
             when coalesce(s.discount_ask, false)
                  and (s.last_call_at at time zone 'Asia/Kolkata')::date >= p_today - 7 then 3
             when c.n_attempts = 0 then 4
             when c.stage <> 'later' and p_today - c.lcd between 3 and 14 then 5
           end as g
      from live c
      left join first_p fp on fp.lead_id = c.lead_id
      left join private.lead_signal s on s.lead_id = c.lead_id
      left join private.lead_persona lp on lp.lead_id = c.lead_id
      left join lateral (
        select x.on_date, x.kind
          from (values
                  (case when s.callback_on between p_today - 7 and p_today
                             and (c.lcd is null or c.lcd < s.callback_on) then s.callback_on end,
                   1, 'callback_asked'),
                  (case when c.followup_on between p_today - 14 and p_today
                             and (c.lcd is null or c.lcd < c.followup_on) then c.followup_on end,
                   2, 'followup_date'),
                  (case when c.stage = 'later' and c.recontact_on between p_today - 14 and p_today
                             and (c.lcd is null or c.lcd < c.recontact_on) then c.recontact_on end,
                   3, 'recontact_date')) as x (on_date, k, kind)
         where x.on_date is not null
         order by x.on_date, x.k
         limit 1) as cb on true
  ),
  keyed as (
    select cl.*,
           case cl.g
             when 1 then (cl.due - date '2000-01-01')::numeric
             when 2 then (cl.cb_on - date '2000-01-01')::numeric
             when 3 then -extract(epoch from greatest(cl.last_call_at, cl.last_connected_at))
             when 4 then -((cl.entry_date - date '2000-01-01')::numeric)
             else (case cl.status_bucket when 'int' then 1 when 'fu' then 2 else 3 end)::numeric
           end as k1,
           case cl.g
             when 1 then (case when cl.made_by = 'advisor' then 0 else 1 end)::numeric
             when 5 then (p_today - cl.lcd)::numeric
           end as k2
      from cls cl
     where cl.g is not null
  ),
  ranked as (
    select k.*,
           row_number() over (partition by k.owner_person_id
                              order by k.g, k.tried, k.k1 nulls last, k.k2 nulls last, k.lead_id)::integer as rn
      from keyed k
  )
  select r.owner_person_id,
         r.rn,
         r.lead_id,
         (array['promise', 'callback', 'signal', 'new', 'cold'])[r.g],
         case r.g
           when 1 then case when r.made_by = 'lead' then 'promise_theirs_due'
                            when r.due < p_today then 'promise_mine_overdue'
                            else 'promise_mine_today' end
           when 2 then r.cb_kind
           when 3 then case when r.stage = 'rte' then 'ready_to_enrol' else 'discount_asked' end
           when 4 then 'new_lead'
           else 'cold'
         end,
         jsonb_strip_nulls(
           case r.g
             when 1 then jsonb_build_object('what', private.cut_at_word(r.what, 120), 'due', r.due,
                                            'made_by', r.made_by, 'days', p_today - r.due)
             when 2 then jsonb_build_object('on', r.cb_on)
             when 3 then case when r.stage = 'rte' then '{}'::jsonb
                              else jsonb_build_object('on', (r.last_call_at at time zone 'Asia/Kolkata')::date) end
             when 4 then jsonb_build_object('on', r.entry_date)
             else jsonb_build_object('days', p_today - r.lcd)
           end
           || case when r.tried then jsonb_build_object('tried_at', r.last_attempt_at) else '{}'::jsonb end),
         r.persona_code,
         r.persona_suggested,
         r.status_bucket,
         r.last_connected_at
    from ranked r
$$;

-- For each owner in p_pas: their leads in the caller's scope that connected today, and those that
-- connected today or that the owner ticked "Called" today; only the leads of pod p_pod when it is
-- not null.
create function private.call_list_called(v private.access_ctx, p_today date, p_pas bigint[], p_pod text)
returns table (person_id bigint, connected_today bigint, called_today bigint)
language sql
stable
as $$
  with mine as (
    select l.owner_person_id as pid, l.lead_id,
           coalesce((l.last_connected_at at time zone 'Asia/Kolkata')::date = p_today, false) as conn
      from private.lead l
     where l.owner_person_id = any (p_pas)
       and (p_pod is null or l.pod = p_pod)
       and private.in_scope(l, v)
  ),
  ticked as (
    select distinct pe.person_id as pid, d.lead_id
      from private.person pe
      join private.app_user u on u.email = pe.email
      join private.call_list_done d on d.user_id = u.user_id
     where pe.person_id = any (p_pas) and d.day = p_today
  )
  select m.pid,
         count(*) filter (where m.conn),
         count(*) filter (where m.conn or t.lead_id is not null)
    from mine m
    left join ticked t on t.pid = m.pid and t.lead_id = m.lead_id
   group by m.pid
$$;

-- ---------------------------------------------------------------------------
-- The brief's helpers
-- ---------------------------------------------------------------------------

-- How many of the leads p_ids raised the objection theme p_theme (an objection item in their own
-- words or an advisor's summary they confirmed, or an objection exchange). A count only.
create function private.brief_raised(p_ids text[], p_theme text)
returns integer
language sql
stable
as $$
  select count(distinct x.lead_id)::integer
    from (select i.lead_id
            from private.lead_item i
           where i.lead_id = any (p_ids) and i.kind = 'objection' and i.category = p_theme
             and i.source in ('stated', 'confirmed_summary')
          union all
          select ox.lead_id
            from private.objection_exchange ox
           where ox.lead_id = any (p_ids) and ox.objection_theme = p_theme) as x
$$;

-- The lead chat's group of enrolled leads like this one, in one pass over the enrolled leads instead
-- of one pass per basis: the same peers as private.chat_peer_ids (not the lead itself, not removed,
-- not erased, not a prior customer, analysed, enrolled) and the same first basis with at least
-- p_min of them as private.chat_basis (persona, experience band and role domain; persona and band;
-- persona and role; persona; band and role; the persona is the counted one, or a provisional lead's
-- suggested one). kind and peers are that basis and its leads (null when none has p_min);
-- persona_peers are the enrolled peers of the persona alone, whatever their number (null without a
-- persona). Lead ids stay inside the database: only the brief's helpers read them.
create function private.brief_group(p_lead_id text, p_min integer,
                                    out kind text, out peers text[], out persona_peers text[])
language plpgsql
stable
set search_path = ''
as $$
declare
  v_code text;
  v_sugg text;
  v_pc   text;
  v_band text;
  v_role text;
  v_all  record;
begin
  select lp.persona_code, lp.persona_suggested, nullif(btrim(l.experience_band), ''), nullif(btrim(l.role_domain), '')
    into v_code, v_sugg, v_band, v_role
    from private.lead l
    left join private.lead_persona lp on lp.lead_id = l.lead_id
   where l.lead_id = p_lead_id;
  if not found then
    return;
  end if;
  v_pc := case when v_code ~ '^P[0-9]{2}$' then v_code when v_code = 'PROV' and v_sugg is not null then v_sugg end;

  -- the enrolled leads come from lead_enrolled_idx (below), never from a scan of every lead
  with e as (
    select l.lead_id, lp.persona_code as pc, l.experience_band as band, l.role_domain as role
      from private.lead l
      left join private.lead_persona lp on lp.lead_id = l.lead_id
     where (l.enrolled or l.stage = 'enrolled')
       and l.lead_id <> p_lead_id
       and l.removed_at is null
       and not l.prior_customer
       and not exists (select 1 from private.erasure_suppression s where s.lead_id = l.lead_id)
       and exists (select 1 from private.lead_item i where i.lead_id = l.lead_id)
  )
  select coalesce(array_agg(e.lead_id order by e.lead_id)
                    filter (where e.pc = v_pc and e.band = v_band and e.role = v_role), '{}') as b1,
         coalesce(array_agg(e.lead_id order by e.lead_id) filter (where e.pc = v_pc and e.band = v_band), '{}') as b2,
         coalesce(array_agg(e.lead_id order by e.lead_id) filter (where e.pc = v_pc and e.role = v_role), '{}') as b3,
         coalesce(array_agg(e.lead_id order by e.lead_id) filter (where e.pc = v_pc), '{}') as b4,
         coalesce(array_agg(e.lead_id order by e.lead_id) filter (where e.band = v_band and e.role = v_role), '{}')
           as b5
    into v_all
    from e;

  if v_pc is not null then
    persona_peers := v_all.b4;
  end if;
  if v_pc is not null and v_band is not null and v_role is not null and cardinality(v_all.b1) >= p_min then
    kind := 'persona_experience_role'; peers := v_all.b1;
  elsif v_pc is not null and v_band is not null and cardinality(v_all.b2) >= p_min then
    kind := 'persona_experience'; peers := v_all.b2;
  elsif v_pc is not null and v_role is not null and cardinality(v_all.b3) >= p_min then
    kind := 'persona_role'; peers := v_all.b3;
  elsif v_pc is not null and cardinality(v_all.b4) >= p_min then
    kind := 'persona'; peers := v_all.b4;
  elsif v_band is not null and v_role is not null and cardinality(v_all.b5) >= p_min then
    kind := 'experience_role'; peers := v_all.b5;
  end if;
end
$$;

-- At most one advisor reply summary for the objection theme p_theme, chosen as the lead chat
-- chooses its peer replies: from p_peers, the group of enrolled leads like this one
-- (private.brief_group with at least 30, as the chat), a theme this lead raised and at least 10 of
-- the group raised, an exchange whose outcome is advanced, newest first. Additionally never a
-- summary with a digit, a percent sign or a currency sign or word. Returns the summary text only
-- (cut at a word to 140 characters), or null.
create function private.brief_peer_reply(p_lead_id text, p_theme text, p_peers text[])
returns text
language plpgsql
stable
set search_path = ''
as $$
declare
  v_text text;
begin
  if p_theme is null or p_peers is null or private.brief_raised(array[p_lead_id], p_theme) = 0 then
    return null;
  end if;
  if private.brief_raised(p_peers, p_theme) < 10 then
    return null;
  end if;
  select ox.advisor_reply_summary into v_text
    from private.objection_exchange ox
    left join private.call c on c.call_id = ox.call_id and c.lead_id = ox.lead_id
   where ox.lead_id = any (p_peers)
     and ox.objection_theme = p_theme
     and ox.outcome = 'advanced'
     and private.brief_summary_ok(ox.advisor_reply_summary)
   order by c.started_at desc nulls last, ox.exchange_id desc
   limit 1;
  return private.cut_at_word(v_text, 140);
end
$$;

-- Counts for "what worked" when there is no playbook line and no summary: of the enrolled leads of
-- the same persona (p_persona_peers from private.brief_group, at least 30), how many raised the
-- theme (at least 10). {raised, enrolled} or null.
create function private.brief_counts(p_persona_peers text[], p_theme text)
returns jsonb
language plpgsql
stable
set search_path = ''
as $$
declare
  v_n integer;
  v_k integer;
begin
  if p_persona_peers is null or p_theme is null then
    return null;
  end if;
  v_n := cardinality(p_persona_peers);
  if v_n < 30 then
    return null;
  end if;
  v_k := private.brief_raised(p_persona_peers, p_theme);
  if v_k < 10 then
    return null;
  end if;
  return jsonb_build_object('raised', v_k, 'enrolled', v_n);
end
$$;

-- The five lines of the brief for one lead (the caller checks scope first). Only this lead's own
-- rows, plus from other leads at most an approved playbook line, one reply summary or counts.
create function private.lead_brief_body(p_lead_id text, p_today date)
returns jsonb
language plpgsql
stable
set search_path = ''
as $$
declare
  v_lead     private.lead%rowtype;
  v_code     text;
  v_sugg     text;
  v_pc       text;
  v_analysed boolean;
  v_call_id  text;
  v_call_at  timestamptz;
  v_call_ms  bigint;
  v_sum      text;
  v_sum_at   timestamptz;
  v_last     jsonb;
  v_pmade    text;
  v_pwhat    text;
  v_pdue     date;
  v_pn       bigint;
  v_promise  jsonb;
  v_words    jsonb;
  v_theme    text;
  v_basis    text;
  v_quote    text;
  v_expect   jsonb;
  v_play     text;
  v_flag     boolean;
  v_peers    text[];
  v_ppeers   text[];
  v_summary  text;
  v_counts   jsonb;
begin
  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found then
    return null;
  end if;
  select lp.persona_code, lp.persona_suggested into v_code, v_sugg
    from private.lead_persona lp where lp.lead_id = p_lead_id;
  v_pc := case when v_code ~ '^P[0-9]{2}$' then v_code when v_code = 'PROV' then v_sugg end;
  v_analysed := exists (select 1 from private.call_analysis ca where ca.lead_id = p_lead_id);

  -- Last call: the latest connected call, with its summary or the latest earlier one.
  select c.call_id, c.started_at, c.duration_ms into v_call_id, v_call_at, v_call_ms
    from private.call c
   where c.lead_id = p_lead_id and c.connected
   order by c.started_at desc, c.call_id desc
   limit 1;
  if v_call_id is not null then
    select s.summary, s.started_at into v_sum, v_sum_at
      from (select x.e ->> 'summary' as summary, c.started_at, c.call_id, 1 as src, 0 as ver
              from private.lead_insight li
              cross join lateral jsonb_array_elements(
                case when jsonb_typeof(li.card -> 'call_summaries') = 'array'
                     then li.card -> 'call_summaries' else '[]'::jsonb end) as x (e)
              join private.call c on c.call_id = x.e ->> 'call_id' and c.lead_id = li.lead_id
             where li.lead_id = p_lead_id and jsonb_typeof(x.e) = 'object'
            union all
            select ca.card ->> 'summary', c.started_at, c.call_id, 2, ca.version
              from private.call_analysis ca
              join private.call c on c.call_id = ca.call_id and c.lead_id = ca.lead_id
             where ca.lead_id = p_lead_id) as s
     where nullif(btrim(s.summary), '') is not null and s.started_at <= v_call_at
     order by s.call_id = v_call_id desc, s.started_at desc, s.src, s.ver desc, s.call_id desc
     limit 1;
    v_last := jsonb_build_object('at', v_call_at, 'duration_ms', v_call_ms,
                                 'summary', private.cut_at_word(v_sum, 140), 'summary_at', v_sum_at);
  end if;

  -- Open promise: the open, unmarked one due first; how many others.
  select p.made_by, p.what, private.promise_due(p.due_on, p.made_on), count(*) over ()
    into v_pmade, v_pwhat, v_pdue, v_pn
    from private.promise p
   where p.lead_id = p_lead_id and p.state = 'open'
     and not exists (
       select 1 from private.promise_mark m where m.lead_id = p.lead_id and m.promise_key = p.promise_key)
   order by 3, p.made_by = 'lead', p.promise_key
   limit 1;
  if v_pmade is not null then
    v_promise := jsonb_build_object('made_by', v_pmade, 'what', private.cut_at_word(v_pwhat, 120),
                                    'due', v_pdue, 'days_overdue', p_today - v_pdue, 'more', v_pn - 1);
  end if;

  -- Their words: up to two of the lead's own pain and motivation quotes of 90 characters or less,
  -- never cut; primary first, newest call first.
  select coalesce(jsonb_agg(w.quote order by w.ord), '[]'::jsonb) into v_words
    from (select q.quote,
                 row_number() over (order by q.is_primary desc, q.call_started_at desc nulls last, q.item_id) as ord
            from (select distinct on (i.quote) i.quote, i.is_primary, i.call_started_at, i.item_id
                    from private.lead_item i
                   where i.lead_id = p_lead_id and i.source = 'stated' and i.kind in ('pain', 'motivation')
                     and i.quote is not null and btrim(i.quote) <> '' and length(i.quote) <= 90
                   order by i.quote, i.is_primary desc, i.call_started_at desc nulls last, i.item_id) as q) as w
   where w.ord <= 2;

  -- Expect: the last objection that met pushback or no answer; else the lead's reason in "why not
  -- enrolled" (high or medium confidence); else the theme the lead raised most.
  select ox.objection_theme,
         case ox.outcome when 'pushback' then 'pushback' else 'no_answer' end,
         case when length(ox.lead_quote) <= 90 then nullif(btrim(ox.lead_quote), '') end
    into v_theme, v_basis, v_quote
    from private.objection_exchange ox
    left join private.call c on c.call_id = ox.call_id and c.lead_id = ox.lead_id
   where ox.lead_id = p_lead_id and ox.outcome in ('pushback', 'unanswered')
   order by c.started_at desc nulls last, ox.exchange_id desc
   limit 1;
  if v_theme is null then
    select li.not_enrolled ->> 'lead_reason' into v_theme
      from private.lead_insight li
     where li.lead_id = p_lead_id
       and li.not_enrolled ->> 'confidence' in ('high', 'medium')
       and li.not_enrolled ->> 'lead_reason' ~ '^[A-Z][A-Z0-9_]{1,31}$';
    if v_theme is not null then
      v_basis := 'not_enrolled';
    end if;
  end if;
  if v_theme is null then
    select x.code into v_theme
      from (select i.category as code, i.call_started_at as at
              from private.lead_item i
             where i.lead_id = p_lead_id and i.kind = 'objection' and i.category is not null
               and i.source in ('stated', 'confirmed_summary')
            union all
            select ox.objection_theme, c.started_at
              from private.objection_exchange ox
              left join private.call c on c.call_id = ox.call_id and c.lead_id = ox.lead_id
             where ox.lead_id = p_lead_id) as x
     group by x.code
     order by count(*) desc, max(x.at) desc nulls last, x.code
     limit 1;
    if v_theme is not null then
      v_basis := 'most_raised';
    end if;
  end if;
  if v_theme is not null then
    if v_quote is null then
      select i.quote into v_quote
        from private.lead_item i
       where i.lead_id = p_lead_id and i.kind = 'objection' and i.category = v_theme and i.source = 'stated'
         and i.quote is not null and btrim(i.quote) <> '' and length(i.quote) <= 90
       order by i.is_primary desc, i.call_started_at desc nulls last, i.item_id
       limit 1;
    end if;
    v_expect := jsonb_build_object(
      'theme', v_theme,
      'label', (select t.label from app.taxonomy_label t where t.code = v_theme),
      'quote', v_quote,
      'basis', v_basis);

    -- What worked: an active approved playbook line for this persona and theme; one reply summary
    -- (flag brief_peer_replies); else counts.
    if v_pc is not null then
      select s.text into v_play
        from app.playbook_snippet s
       where s.active and s.approved_at is not null and s.pid = v_pc
         and s.trigger_kind = 'objection' and s.trigger_code = v_theme
       order by s.approved_at desc, s.snippet_id desc
       limit 1;
    end if;
    v_flag := exists (
      select 1 from private.app_flag f where f.name = 'brief_peer_replies' and f.value = 'true'::jsonb);
    if v_flag or v_play is null then
      select g.peers, g.persona_peers into v_peers, v_ppeers from private.brief_group(p_lead_id, 30) as g;
    end if;
    if v_flag then
      v_summary := private.brief_peer_reply(p_lead_id, v_theme, v_peers);
    end if;
    if v_play is null and v_summary is null then
      v_counts := private.brief_counts(v_ppeers, v_theme);
    end if;
  end if;

  return jsonb_build_object(
    'today', p_today,
    'lead_id', v_lead.lead_id,
    'persona_code', v_code,
    'persona_suggested', v_sugg,
    'status_bucket', v_lead.status_bucket,
    'lead_status', v_lead.lead_status,
    'analysed', v_analysed,
    'last_call', v_last,
    'promise', v_promise,
    'words', v_words,
    'expect', v_expect,
    -- with the flag off there is no summary key at all
    'worked', jsonb_build_object('theme', v_theme, 'playbook', private.cut_at_word(v_play, 140),
                                 'summary', v_summary, 'counts', v_counts)
              - case when coalesce(v_flag, false) then '' else 'summary' end);
end
$$;

-- ---------------------------------------------------------------------------
-- api.call_list: one advisor's list
-- ---------------------------------------------------------------------------
-- p_pa: an advisor in the caller's scope (a manager: someone who owns a lead in their scope;
-- leadership and admin: anyone); an advisor may pass only their own id; null is the caller's own.
-- Otherwise not_found. p_all: up to 200 rows from rank 1 instead of the first 12.
create function api.call_list(p_pa bigint default null, p_all boolean default false)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_pa    bigint;
  v_today date;
  v_cap   integer;
  v_limit integer;
  v_rows  jsonb;
  v_total bigint;
  v_shown bigint;
  v_done  bigint;
begin
  v := private.current_access();
  perform private.rate_check(v, 'list');

  v_pa := coalesce(p_pa, v.person_id);
  if p_pa is not null and p_pa is distinct from v.person_id then
    if v.app_role = 'pa' then
      raise exception 'not_found' using errcode = 'P0002';
    elsif v.app_role = 'manager' then
      if not exists (select 1 from private.lead l where l.owner_person_id = p_pa and private.in_scope(l, v)) then
        raise exception 'not_found' using errcode = 'P0002';
      end if;
    elsif not exists (select 1 from private.person pe where pe.person_id = p_pa) then
      raise exception 'not_found' using errcode = 'P0002';
    end if;
  end if;

  v_today := private.today_ist();
  v_cap := 12;
  v_limit := case when coalesce(p_all, false) then 200 else v_cap end;

  select coalesce(jsonb_agg(jsonb_build_object(
           'rank', r.pos,
           'lead_id', r.lead_id,
           'group', r.grp,
           'reason', r.reason,
           'facts', r.facts,
           'persona_code', r.persona_code,
           'persona_suggested', r.persona_suggested,
           'status_bucket', r.status_bucket,
           'last_connected_at', r.last_connected_at,
           'owner_person_id', r.owner_person_id) order by r.pos) filter (where r.pos <= v_limit), '[]'::jsonb),
         count(*)
    into v_rows, v_total
    from private.call_list_rows(v, v_today, array[v_pa], null) as r;
  v_shown := least(v_total, v_limit);

  select coalesce(sum(c.called_today), 0) into v_done
    from private.call_list_called(v, v_today, array[v_pa], null) as c;

  perform private.log_list_once(v, jsonb_build_object('fn', 'call_list', 'pa', v_pa), v_shown::integer);

  return jsonb_build_object(
    'today', v_today,
    'cap', v_cap,
    'total', v_total,
    'shown', v_shown,
    'called_today', v_done,
    'next_refresh_at', private.next_facts_refresh(),
    'rows', v_rows);
end
$$;

-- ---------------------------------------------------------------------------
-- api.call_list_team: one row per advisor in scope
-- ---------------------------------------------------------------------------
-- Advisors: the owners of the leads in the caller's scope, the people the filter options and the
-- home breakdown list for them, in either team mode. A manager's rows count each advisor's list
-- exactly as api.call_list(p_pa) returns it to them. Leadership and admin must name a pod (nobody
-- else may): its advisors, each counted over their leads of that pod only.
create function api.call_list_team(p_pod text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_today date;
  v_pas   bigint[];
  v_out   jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'list');

  if v.app_role in ('leadership', 'admin') then
    if p_pod is null or length(p_pod) < 1 or length(p_pod) > 100 then
      raise exception 'invalid_argument' using errcode = '22023', detail = 'pod';
    end if;
  elsif p_pod is not null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'pod';
  end if;

  v_today := private.today_ist();

  select coalesce(array_agg(distinct l.owner_person_id), '{}'::bigint[]) into v_pas
    from private.lead l
   where l.owner_person_id is not null
     and private.in_scope(l, v)
     and (v.app_role in ('leadership', 'admin') or l.owner_person_id = v.person_id
          or l.manager_person_id = v.person_id)
     and (p_pod is null or l.pod = p_pod);

  with r as (
    select * from private.call_list_rows(v, v_today, v_pas, p_pod)
  ),
  agg as (
    select r.owner_person_id as pid,
           count(*) as to_call,
           count(*) filter (where r.grp = 'promise' and (r.facts ->> 'days')::integer > 0) as overdue,
           count(*) filter (where r.grp = 'signal') as signals
      from r
     group by r.owner_person_id
  ),
  tops as (
    select r.owner_person_id as pid,
           jsonb_build_object('group', r.grp, 'reason', r.reason, 'facts', r.facts,
                              'status_bucket', r.status_bucket) as j
      from r
     where r.pos = 1
  ),
  called as (
    select c.person_id as pid, c.connected_today, c.called_today
      from private.call_list_called(v, v_today, v_pas, p_pod) as c
  ),
  per as (
    select p.pid, pe.name,
           coalesce(a.to_call, 0) as to_call,
           coalesce(a.overdue, 0) as overdue,
           coalesce(a.signals, 0) as signals,
           coalesce(c.connected_today, 0) as connected_today,
           coalesce(c.called_today, 0) as called_today,
           t.j as top
      from unnest(v_pas) as p (pid)
      left join private.person pe on pe.person_id = p.pid
      left join agg a on a.pid = p.pid
      left join tops t on t.pid = p.pid
      left join called c on c.pid = p.pid
  )
  select jsonb_build_object(
    'today', v_today,
    'pod', p_pod,
    'totals', jsonb_build_object(
      'to_call', coalesce(sum(x.to_call), 0),
      'overdue_promises', coalesce(sum(x.overdue), 0),
      'buying_signals', coalesce(sum(x.signals), 0),
      'connected_today', coalesce(sum(x.connected_today), 0),
      'called_today', coalesce(sum(x.called_today), 0)),
    'rows', coalesce(jsonb_agg(jsonb_build_object(
      'person_id', x.pid,
      'name', x.name,
      'to_call', x.to_call,
      'overdue_promises', x.overdue,
      'buying_signals', x.signals,
      'connected_today', x.connected_today,
      'called_today', x.called_today,
      'top', x.top) order by x.to_call desc, x.name, x.pid), '[]'::jsonb))
    into v_out
    from per x;

  perform private.log_list_once(
    v, jsonb_build_object('fn', 'call_list_team', 'pod', p_pod), jsonb_array_length(v_out -> 'rows'));

  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- api.lead_brief: the pre-call brief for one lead
-- ---------------------------------------------------------------------------
create function api.lead_brief(p_lead_id text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v      private.access_ctx;
  v_lead private.lead%rowtype;
  v_out  jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'open');
  perform private.valid_lead_id(p_lead_id);

  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found or not private.in_scope(v_lead, v) then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  v_out := private.lead_brief_body(v_lead.lead_id, private.today_ist());

  perform private.log_access(v, 'open_lead', v_lead.lead_id, jsonb_build_object('view', 'brief'), 1);

  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- api.call_list_mark: the caller's "Called" tick for today
-- ---------------------------------------------------------------------------
-- Only on a lead the caller owns (in scope and owner_person_id the caller's person): a tick is the
-- owner's, and a tick by anyone else would be stored and never read, so it is refused as not_found.
create function api.call_list_mark(p_lead_id text, p_done boolean)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_lead  private.lead%rowtype;
  v_today date;
  v_done  bigint;
begin
  v := private.current_access();
  perform private.rate_check(v, 'mark');
  perform private.require_writable();
  perform private.valid_lead_id(p_lead_id);
  if p_done is null then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'done';
  end if;

  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found or not private.in_scope(v_lead, v) or v_lead.owner_person_id is distinct from v.person_id
     or v.person_id is null then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  v_today := private.today_ist();
  if p_done then
    insert into private.call_list_done as d (user_id, lead_id, day)
    values (v.user_id, v_lead.lead_id, v_today)
    on conflict (user_id, lead_id, day) do nothing;
  else
    delete from private.call_list_done d
     where d.user_id = v.user_id and d.lead_id = v_lead.lead_id and d.day = v_today;
  end if;

  select coalesce(sum(c.called_today), 0) into v_done
    from private.call_list_called(v, v_today, array[v.person_id], null) as c;

  perform private.log_access(
    v, 'list', v_lead.lead_id, jsonb_build_object('fn', 'call_list_mark', 'done', p_done), 1);

  return jsonb_build_object('ok', true, 'lead_id', v_lead.lead_id, 'done', p_done, 'day', v_today,
                            'called_today', v_done);
end
$$;

-- ---------------------------------------------------------------------------
-- worker.prune_call_list: the nightly retention of the ticks
-- ---------------------------------------------------------------------------
create function worker.prune_call_list()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_n bigint;
begin
  delete from private.call_list_done d where d.day < private.today_ist() - 7;
  get diagnostics v_n = row_count;
  return jsonb_build_object('call_list_done', v_n);
end
$$;

comment on function worker.prune_call_list() is
  'Nightly retention of private.call_list_done (worker only): deletes ticks of IST days more than 7 '
  'days before today. Returns the count.';

-- ---------------------------------------------------------------------------
-- Grants
-- ---------------------------------------------------------------------------

revoke all on function private.json_date(jsonb) from public, anon, authenticated, service_role;
revoke all on function private.cut_at_word(text, integer) from public, anon, authenticated, service_role;
revoke all on function private.brief_summary_ok(text) from public, anon, authenticated, service_role;
revoke all on function private.next_facts_refresh() from public, anon, authenticated, service_role;
revoke all on function private.lead_signal_from_analysis() from public, anon, authenticated, service_role;
revoke all on function private.call_list_rows(private.access_ctx, date, bigint[], text)
  from public, anon, authenticated, service_role;
revoke all on function private.call_list_called(private.access_ctx, date, bigint[], text)
  from public, anon, authenticated, service_role;
revoke all on function private.log_list_once(private.access_ctx, jsonb, integer)
  from public, anon, authenticated, service_role;
revoke all on function private.brief_raised(text[], text) from public, anon, authenticated, service_role;
revoke all on function private.brief_group(text, integer) from public, anon, authenticated, service_role;
revoke all on function private.brief_peer_reply(text, text, text[]) from public, anon, authenticated, service_role;
revoke all on function private.brief_counts(text[], text) from public, anon, authenticated, service_role;
revoke all on function private.lead_brief_body(text, date) from public, anon, authenticated, service_role;

revoke all on function api.call_list(bigint, boolean) from public, anon, authenticated, service_role;
revoke all on function api.call_list_team(text) from public, anon, authenticated, service_role;
revoke all on function api.lead_brief(text) from public, anon, authenticated, service_role;
revoke all on function api.call_list_mark(text, boolean) from public, anon, authenticated, service_role;
grant execute on function api.call_list(bigint, boolean) to authenticated;
grant execute on function api.call_list_team(text) to authenticated;
grant execute on function api.lead_brief(text) to authenticated;
grant execute on function api.call_list_mark(text, boolean) to authenticated;

revoke all on function worker.prune_call_list() from public, anon, authenticated, service_role;
grant execute on function worker.prune_call_list() to hub_worker;

reset role;
