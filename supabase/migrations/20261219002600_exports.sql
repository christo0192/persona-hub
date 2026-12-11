-- Export to Excel: the server side. The browser builds the file; the database hands it the rows
-- through three api functions, with the same scope, filters and audit as every other read.
--
--   api.export_leads_start(p_filters, p_sort)   checks the filters and sort exactly as
--                                               api.list_leads, counts the matching leads, and
--                                               either refuses (over the cap: no run, no log row)
--                                               or opens a run and writes ONE access-log row
--                                               (action export)
--   api.export_leads_page(p_export_id, p_after)  the run's next page: at most 2,000 leads in
--                                               lead-id order, read with the run's stored filters
--                                               and pinned day; scope and access checked again on
--                                               every page; not logged per page
--   api.export_lead_start(p_lead_id)            one lead: checks scope, opens a run, writes ONE
--                                               access-log row (action export, with the lead id);
--                                               the data then comes from open_lead and
--                                               lead_activity, logged as they always are
--
-- A run (private.export_run) is operational state, not the audit (the audit is the access log):
-- one forward pass in lead-id order, each page continuing after the last lead of the page before;
-- the last page may be asked for again (its answer was lost), as often as the caller's list rate
-- allows: the same id range comes back (every lead in it that matches now, so nothing between two
-- pages is skipped), and the count of leads sent grows by the leads beyond the lost answer's count
-- (it never goes down); anything else is invalid_cursor. A run goes on until
-- no matching lead is left, so leads that start to match during the run are sent too, but it never
-- sends more leads than the cap it started with: when the cap stops it while more leads match, the
-- last page says so (more_exist). The leads counted at start (planned) are only reported; the leads
-- sent can end above them (leads that started to match) or below them (leads that left the scope or
-- the filters). A run expires 30 minutes after it started (invalid_state, detail export_expired); it
-- is the caller's own (another user's run, or an unknown id, is not_found). Each start deletes every
-- run older than 2 days, anyone's (by export_run_started_idx), so no prune job is needed.
--
-- Audit of a leads export: the start row (rows_returned = the leads counted, details with the cap,
-- the most the run can ever send) and, when the count of leads sent ends different, a closing row
-- for the run (action export, same export_id, stage "finished" or "expired", rows_returned = the
-- leads sent). "finished" is written by the page that ends the run, and again when the finished
-- run's last page asked for again raises the count (the latest closing row holds the run's count);
-- a run that stops early (cancelled, abandoned) is settled once it has expired, by the next export
-- start of anyone (private.export_settle), before it can be pruned. Until then the run row holds
-- the count, and nothing more can leave an expired run (a page that waited while the run was
-- settled is refused). The count is the leads of the caller's file when every answer arrived; a
-- page asked for again adds only the leads beyond the lost answer's count, so a lead that stopped
-- matching while another started in the same range in between is counted once for the two.
--
-- "Today" (the IST day) is pinned at start: every page computes the to-do state and the
-- formatted-date months with the run's day, so an export that runs across midnight (or across the
-- 1st of a month) keeps the window and the stages of its first page.
--
-- The leads export's rows come in lead-id order, not in the chosen sort: each row carries sort_key,
-- the key api.list_leads orders by for that sort, and ties in it are
-- in lead-id order in the database's own collation, as the pages arrive: a stable sort of the rows,
-- in arrival order, by sort_key alone gives the table's order, whatever the collation. A lead-id keyset cannot skip or repeat a lead while data changes,
-- and a page walks the lead primary key in order and stops at its limit (without a to-do filter the
-- open-promise date is looked up per lead, by the promise primary key, instead of for the whole
-- database; with one, every lead in scope needs its state anyway and the whole set is read once,
-- as api.list_leads reads it).
--
-- The count and the page query are planned with each call's own values (plan_cache_mode is set
-- to force_custom_plan for that one statement, then put back). A plan cached for any values keeps
-- every "filter not given" test, so it would compute the to-do state of every lead in scope and
-- sort them on every page; planned with the values, an unused filter disappears, the count without
-- a to-do filter reads the leads alone, and a page walks the primary key from p_after and stops
-- at the limit. A to-do filter (stages, todo) still needs the state of every lead it passes over:
-- such a page costs about one pass over the caller's scope, like one api.list_leads call.
--
-- Rows carry what the Leads table shows; api.list_leads withholds no column by role, so neither do
-- these rows (the browser applies the table's column rule). No quotes, no lead names or contacts.
--
-- Flags (private.app_flag, read on every call):
--   export_roles     roles that may export; [] switches export off for everyone at once
--                    (default every role); checked on every page too
--   export_max_rows  the most leads one export may hold (default 100,000); a missing or malformed
--                    value counts as the default
-- Rate limits: starts of both kinds count against the new action export (20 an hour); pages count
-- against list (as a page of api.list_leads does), so even repeated pages are bounded.
--
-- New private helpers (owned by hub_api, execute for nobody else):
--   private.lead_list_filters(jsonb)  the filters object of api.list_leads, checked exactly as
--                                     list_leads checks it (same errors and details)
--   private.export_allowed(access_ctx) export_roles, or not_authorised
--   private.export_settle(timestamptz) closing rows of expired runs, and the prune of old runs
--   private.export_lead_rows(...)     the matching leads with the export row's columns; plain SQL
--                                     without settings so the planner inlines it into the count
--                                     and the page queries
-- api.list_leads is not changed: its filter predicate stays inline (it is the hot path), and
-- db/tests/test_exports.py compares the two on every filter key, role and sort, so they cannot
-- drift apart unnoticed.

set role hub_api;

-- ---------------------------------------------------------------------------
-- The run table, the rate action, the flags
-- ---------------------------------------------------------------------------

create table private.export_run (
  export_id    uuid primary key default gen_random_uuid(),
  user_id      uuid not null,
  app_role     text not null check (app_role in ('pa', 'manager', 'leadership', 'admin')),
  kind         text not null check (kind in ('leads', 'lead')),
  lead_id      text check (lead_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  filters      jsonb check (filters is null or jsonb_typeof(filters) = 'object'),
  sort         text check (sort in ('priority', 'last_call', 'entry_date', 'lead_id')),
  today        date not null,
  planned      integer not null check (planned >= 0),
  cap          integer not null check (cap >= 0),
  rows_sent    integer not null default 0 check (rows_sent >= 0 and rows_sent <= cap),
  pages        integer not null default 0 check (pages >= 0),
  page_after   text,
  last_lead_id text,
  last_page_rows integer not null default 0 check (last_page_rows >= 0),
  done         boolean not null default false,
  more_exist   boolean not null default false,
  closed       boolean not null default false,
  started_at   timestamptz not null default now(),
  constraint export_run_kind_shape check (
    (kind = 'leads' and lead_id is null and filters is not null and sort is not null)
    or (kind = 'lead' and lead_id is not null and filters is null and sort is null))
);
create index export_run_started_idx on private.export_run (started_at);
alter table private.export_run enable row level security;
revoke all on private.export_run from public, anon, authenticated, service_role;

comment on table private.export_run is
  'One export to Excel in progress: who, what (the filters as sent, checked again on every page, '
  'and the sort, or one lead), the IST day pinned at start, the leads counted at start (planned), '
  'the cap, the keyset position of the last page served and whether the run is done. Operational '
  'state, not the audit (the access log is). Each start deletes every run older than 2 days.';

alter table private.rate_limit drop constraint rate_limit_action_check;
alter table private.rate_limit add constraint rate_limit_action_check check (action in
  ('list', 'search', 'home', 'open', 'calls', 'mark', 'fresh', 'admin', 'me', 'options', 'persona',
   'chat', 'chat_poll', 'chat_read', 'export'));
insert into private.rate_limit (action, per_hour) values ('export', 20);

-- export_roles: the roles that may export; [] switches export off for everyone at once.
-- export_max_rows: the most leads one leads export may hold.
insert into private.app_flag (name, value) values
  ('export_roles', '["pa", "manager", "leadership", "admin"]'::jsonb),
  ('export_max_rows', '100000'::jsonb);

-- ---------------------------------------------------------------------------
-- private.lead_list_filters: the filters object of api.list_leads, checked as list_leads checks it
-- ---------------------------------------------------------------------------
-- The same keys, values, order of checks, errors and details as the inline checks of
-- api.list_leads (20261218002500). null counts as {}. stable: it raises.
create function private.lead_list_filters(
  p_filters       jsonb,
  out buckets     text[],
  out statuses    text[],
  out stages      text[],
  out todo        text,
  out personas    text[],
  out enrolled    boolean,
  out prior       boolean,
  out pa          bigint,
  out pod         text,
  out entry_month text,
  out entry_from  date,
  out entry_to    date)
language plpgsql
stable
set search_path = ''
as $$
declare
  v_filters jsonb;
  v_unknown text[];
begin
  v_filters := coalesce(p_filters, '{}'::jsonb);
  if jsonb_typeof(v_filters) is distinct from 'object' then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'filters must be an object';
  end if;
  select array_agg(k.key order by k.key) into v_unknown
  from jsonb_object_keys(v_filters) as k (key)
  where k.key <> all (array['buckets', 'statuses', 'stages', 'todo', 'personas',
                            'enrolled', 'prior_customer', 'pa', 'pod',
                            'entry_month', 'entry_from', 'entry_to']);
  if v_unknown is not null then
    raise exception 'invalid_filter' using errcode = '22023',
      detail = left('unknown key: ' || array_to_string(v_unknown, ', '), 200);
  end if;

  buckets := private.filter_text_array(v_filters, 'buckets', 10);
  if exists (select 1 from unnest(buckets) as b (x) where b.x not in ('dcd', 'fu', 'int', 'ni', 'other')) then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'buckets';
  end if;
  statuses := private.filter_text_array(v_filters, 'statuses', 200);
  stages := private.filter_text_array(v_filters, 'stages', 20);
  if exists (
    select 1 from unnest(stages) as s (x)
    where s.x not in ('overdue', 'due_today', 'ready_to_enrol', 'promise_open', 'first_call', 'followup_due',
                      'going_quiet', 'on_track', 'waiting', 'not_interested', 'enrolled', 'other_status')
  ) then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'stages';
  end if;
  todo := private.filter_text(v_filters, 'todo', 20);
  if todo is not null and todo not in ('today', 'promise') then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'todo';
  end if;
  personas := private.filter_text_array(v_filters, 'personas', 5);
  if exists (select 1 from unnest(personas) as p (x) where p.x !~ '^(P[0-9]{2}|PROV|NCP|LOG|NMP|INSUF)$') then
    raise exception 'invalid_filter' using errcode = '22023', detail = 'personas';
  end if;
  enrolled := private.filter_boolean(v_filters, 'enrolled');
  prior := private.filter_boolean(v_filters, 'prior_customer');
  pa := private.filter_bigint(v_filters, 'pa');
  pod := private.filter_text(v_filters, 'pod', 100);
  select f.entry_month, f.entry_from, f.entry_to into entry_month, entry_from, entry_to
  from private.entry_filter(v_filters) as f;
end
$$;

revoke all on function private.lead_list_filters(jsonb) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- private.export_allowed: the export_roles switch
-- ---------------------------------------------------------------------------
-- The flag missing, not an array, or without the caller's role: not_authorised.
create function private.export_allowed(v private.access_ctx)
returns void
language plpgsql
stable
set search_path = ''
as $$
declare
  v_roles jsonb;
begin
  select f.value into v_roles from private.app_flag f where f.name = 'export_roles';
  if v_roles is null or jsonb_typeof(v_roles) is distinct from 'array' or not (v_roles ? v.app_role) then
    raise exception 'not_authorised' using errcode = '42501';
  end if;
end
$$;

revoke all on function private.export_allowed(private.access_ctx) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- private.export_lead_rows: the leads an export holds, with the export row's columns
-- ---------------------------------------------------------------------------
-- The scope and filter predicate of api.list_leads, over checked filter values (the date ones as
-- the window private.entry_window gives), with the to-do state of p_today. Only leads after
-- p_after (when given) and up to p_upto (when given), so a caller can walk the lead primary key.
-- promise_due follows list_leads: the earliest due date of the lead's open, unmarked promises,
-- shown only while the stage is a promise stage. sort_key is list_leads' ordering key for p_sort.
-- Plain SQL with no settings, so the planner inlines it; every name is schema-qualified.
create function private.export_lead_rows(
  v           private.access_ctx,
  p_buckets   text[],
  p_statuses  text[],
  p_stages    text[],
  p_todo      text,
  p_personas  text[],
  p_enrolled  boolean,
  p_prior     boolean,
  p_pa        bigint,
  p_pod       text,
  p_lo        date,
  p_hi        date,
  p_none      boolean,
  p_today     date,
  p_sort      text,
  p_after     text,
  p_upto      text)
returns table (
  lead_id           text,
  entry_date        date,
  role_domain       text,
  experience_band   text,
  city              text,
  persona_code      text,
  persona_suggested text,
  lead_status       text,
  status_bucket     text,
  enrolled          boolean,
  prior_customer    boolean,
  todo_state        text,
  promise_due       date,
  followup_on       date,
  last_call_at      timestamptz,
  calls             integer,
  connected_calls   integer,
  owner_name        text,
  pod               text,
  sort_key          numeric)
language sql
stable
as $$
  select
    l.lead_id, l.entry_date, l.role_domain, l.experience_band, l.city,
    lp.persona_code, lp.persona_suggested, l.lead_status, l.status_bucket,
    l.enrolled or l.stage = 'enrolled', l.prior_customer,
    s.state,
    case when s.state in ('overdue', 'due_today', 'promise_open') then coalesce(op.due, oa.due) end,
    l.followup_on, l.last_attempt_at, l.n_attempts, l.n_connected, o.name, l.pod,
    case p_sort
      when 'priority' then s.state_rank
      when 'last_call' then -coalesce(extract(epoch from l.last_attempt_at), 0)
      when 'entry_date' then -coalesce((l.entry_date - date '1970-01-01')::numeric, 0)
      else 0::numeric
    end
  from private.lead l
  left join private.lead_persona lp on lp.lead_id = l.lead_id
  -- The open-promise date, two ways to the same value. Without a to-do filter (stages, todo) a
  -- caller reads few leads in primary-key order: this lead's open, unmarked promises, by the
  -- promise primary key. With one, every lead in scope needs its state: the whole set at once,
  -- as list_leads reads it. Planned with the call's values, only one of the two runs.
  left join lateral (
    select min(private.promise_due(p.due_on, p.made_on)) as due
    from private.promise p
    where p_stages is null and p_todo is null
      and p.lead_id = l.lead_id and p.state = 'open'
      and not exists (
        select 1 from private.promise_mark m where m.lead_id = p.lead_id and m.promise_key = p.promise_key)
  ) as op on true
  left join (
    select a.lead_id, a.due from private.open_promise_due() as a
    where p_stages is not null or p_todo is not null
  ) as oa on oa.lead_id = l.lead_id
  cross join lateral private.lead_state(
    l.enrolled, l.status_bucket, l.stage, l.n_attempts,
    (l.last_connected_at at time zone 'Asia/Kolkata')::date,
    l.followup_on, l.recontact_on, coalesce(op.due, oa.due), p_today) as s
  left join private.person o on o.person_id = l.owner_person_id
  where private.in_scope(l, v)
    and (p_after is null or l.lead_id > p_after)
    and (p_upto is null or l.lead_id <= p_upto)
    and (p_buckets is null or l.status_bucket = any (p_buckets))
    and (p_statuses is null or l.lead_status = any (p_statuses))
    and (p_stages is null or s.state = any (p_stages))
    and (p_todo is null
         or (p_todo = 'today' and s.todo is not null)
         or (p_todo = 'promise' and s.state in ('overdue', 'due_today')))
    and (p_personas is null or lp.persona_code = any (p_personas))
    and (p_enrolled is null or (l.enrolled or l.stage = 'enrolled') = p_enrolled)
    and (p_prior is null or l.prior_customer = p_prior)
    and (p_pa is null or l.owner_person_id = p_pa)
    and (p_pod is null or l.pod = p_pod)
    and (not p_none or l.entry_date is null)
    and (p_lo is null or l.entry_date >= p_lo)
    and (p_hi is null or l.entry_date < p_hi)
$$;

revoke all on function private.export_lead_rows(
  private.access_ctx, text[], text[], text[], text, text[], boolean, boolean, bigint, text, date, date, boolean,
  date, text, text, text) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- private.export_settle: the closing audit rows of runs that will send nothing more, and the prune
-- ---------------------------------------------------------------------------
-- A leads run that expired without finishing (cancelled, crashed, abandoned) gets its closing
-- access-log row now, when the leads it sent differ from the start row's count: stage "expired",
-- the final count. Then every run older than 2 days goes, anyone's. Called by every start; reads
-- and deletes by export_run_started_idx.
create function private.export_settle(p_now timestamptz)
returns void
language plpgsql
volatile
set search_path = ''
as $$
begin
  with stale as (
    update private.export_run x
       set closed = true
     where x.kind = 'leads' and not x.closed and x.started_at < p_now - interval '30 minutes'
    returning x.export_id, x.user_id, x.app_role, x.rows_sent, x.planned, x.cap, x.more_exist
  )
  insert into private.access_log (user_id, app_role, action, lead_id, filters, rows_returned)
  select s.user_id, s.app_role, 'export', null,
         jsonb_build_object('kind', 'leads', 'export_id', s.export_id, 'stage', 'expired', 'sent', s.rows_sent,
                            'planned', s.planned, 'cap', s.cap, 'more_exist', s.more_exist),
         s.rows_sent
  from stale s
  where s.rows_sent <> s.planned;

  delete from private.export_run r where r.started_at < p_now - interval '2 days';
end
$$;

revoke all on function private.export_settle(timestamptz) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- api.export_leads_start
-- ---------------------------------------------------------------------------
-- Returns {ok: true, export_id, total, cap, today, generated_at, page_size} or, over the cap,
-- {ok: false, reason: "too_many_rows", total, cap, today} (no run, no log row; the start still
-- counts against the rate limit).
create function api.export_leads_start(
  p_filters jsonb default '{}'::jsonb,
  p_sort text default 'priority')
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v          private.access_ctx;
  v_filters  jsonb;
  f          record;
  w          record;
  v_sort     text;
  v_today    date;
  v_now      timestamptz;
  v_cap      integer;
  v_cap_flag jsonb;
  v_total    bigint;
  v_id       uuid;
  v_pcm      text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'export');
  perform private.export_allowed(v);

  -- Filters and sort exactly as api.list_leads checks them.
  v_filters := coalesce(p_filters, '{}'::jsonb);
  select * into f from private.lead_list_filters(v_filters);
  v_sort := coalesce(p_sort, 'priority');
  if v_sort not in ('priority', 'last_call', 'entry_date', 'lead_id') then
    raise exception 'invalid_sort' using errcode = '22023';
  end if;

  v_now := private.now_ist() at time zone 'Asia/Kolkata';
  v_today := private.today_ist();
  select * into w from private.entry_window(f.entry_month, f.entry_from, f.entry_to,
                                            date_trunc('month', v_today)::date);

  select fl.value into v_cap_flag from private.app_flag fl where fl.name = 'export_max_rows';
  v_cap := case when jsonb_typeof(v_cap_flag) = 'number' and (v_cap_flag #>> '{}') ~ '^[0-9]{1,9}$'
                then (v_cap_flag #>> '{}')::integer else 100000 end;

  -- Planned with this call's values (see the header): without a to-do filter the count reads
  -- the leads alone.
  v_pcm := current_setting('plan_cache_mode');
  perform set_config('plan_cache_mode', 'force_custom_plan', true);
  select count(*) into v_total
  from private.export_lead_rows(v, f.buckets, f.statuses, f.stages, f.todo, f.personas, f.enrolled, f.prior,
                                f.pa, f.pod, w.lo, w.hi, w.none_only, v_today, v_sort, null, null) as r;
  perform set_config('plan_cache_mode', v_pcm, true);

  -- closing rows of expired runs, then every run older than 2 days goes, anyone's
  perform private.export_settle(v_now);

  if v_total > v_cap then
    return jsonb_build_object('ok', false, 'reason', 'too_many_rows', 'total', v_total, 'cap', v_cap,
                              'today', v_today);
  end if;

  insert into private.export_run (user_id, app_role, kind, filters, sort, today, planned, cap, started_at)
  values (v.user_id, v.app_role, 'leads', v_filters, v_sort, v_today, v_total, v_cap, v_now)
  returning export_id into v_id;

  perform private.log_access(
    v, 'export', null,
    jsonb_build_object('kind', 'leads', 'export_id', v_id, 'filters', v_filters, 'sort', v_sort,
                       'today', v_today, 'total', v_total, 'cap', v_cap),
    v_total::integer);

  return jsonb_build_object('ok', true, 'export_id', v_id, 'total', v_total, 'cap', v_cap, 'today', v_today,
                            'generated_at', v_now, 'page_size', 2000);
end
$$;

-- ---------------------------------------------------------------------------
-- api.export_leads_page
-- ---------------------------------------------------------------------------
-- p_after: null for the first page, then the next_after of the page before; or the p_after of the
-- last page served again (its answer was lost): the same id range comes back, every lead in it that
-- matches now, and the count grows by the leads beyond the lost answer's count. Returns {rows, next_after (null when the run is done), sent (leads sent so
-- far by this run), planned (counted at start), cap, more_exist (the cap stopped the run while more
-- leads match), repeated}. Once done, further pages are empty.
create function api.export_leads_page(
  p_export_id uuid,
  p_after text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  r        record;
  f        record;
  w        record;
  v_now    timestamptz;
  v_repeat boolean;
  v_n      integer;
  v_rows   jsonb;
  v_count  integer;
  v_more   boolean;
  v_done   boolean;
  v_last   text;
  v_next   text;
  v_sent   integer;
  v_pcm    text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'list');
  perform private.export_allowed(v);

  -- The caller's own leads run; another user's run is never revealed.
  select * into r from private.export_run x
  where x.export_id = p_export_id and x.user_id = v.user_id and x.kind = 'leads'
  for update;
  if not found then
    raise exception 'not_found' using errcode = 'P0002';
  end if;
  v_now := private.now_ist() at time zone 'Asia/Kolkata';
  if r.started_at < v_now - interval '30 minutes' then
    raise exception 'invalid_state' using errcode = '55000', detail = 'export_expired';
  end if;
  -- Closed but not done: settled as expired by a start that held the run first (this call began
  -- just before the 30 minutes were over); its closing row is written, so nothing more is sent.
  if r.closed and not r.done then
    raise exception 'invalid_state' using errcode = '55000', detail = 'export_expired';
  end if;

  -- One forward pass: the next page, or the last page again.
  if p_after is not null and p_after !~ '^[A-Za-z0-9_-]{1,64}$' then
    raise exception 'invalid_cursor' using errcode = '22023';
  end if;
  if p_after is not distinct from r.last_lead_id then
    v_repeat := false;
  elsif r.pages > 0 and p_after is not distinct from r.page_after then
    v_repeat := true;
  else
    raise exception 'invalid_cursor' using errcode = '22023';
  end if;

  -- At most 2,000 leads a page, and never past the run's cap. A finished run sends nothing more
  -- after its last page. A repeat serves the lost page's id range again, up to and including its
  -- last lead: every lead in the range that matches now, bounded only by the cap (finished run or
  -- not). A page with no room left under the cap (v_n = 0) still reads one lead, to tell whether
  -- more match, and ends the run.
  v_n := case
           when not v_repeat then least(2000, r.cap - r.rows_sent)
           else r.cap - (r.rows_sent - r.last_page_rows)
         end;
  if r.done and not v_repeat then
    return jsonb_build_object('rows', '[]'::jsonb, 'next_after', null, 'sent', r.rows_sent,
                              'planned', r.planned, 'cap', r.cap, 'more_exist', r.more_exist,
                              'repeated', false);
  end if;

  -- The run's filters and pinned day; scope as the caller has it now.
  select * into f from private.lead_list_filters(r.filters);
  select * into w from private.entry_window(f.entry_month, f.entry_from, f.entry_to,
                                            date_trunc('month', r.today)::date);

  -- Planned with this call's values (see the header): the lead primary key is walked in order
  -- from p_after and the walk stops at the limit.
  v_pcm := current_setting('plan_cache_mode');
  perform set_config('plan_cache_mode', 'force_custom_plan', true);
  select
    coalesce(jsonb_agg(jsonb_build_object(
      'lead_id', pg.lead_id,
      'entry_date', pg.entry_date,
      'role_domain', pg.role_domain,
      'experience_band', pg.experience_band,
      'city', pg.city,
      'persona_code', pg.persona_code,
      'persona_suggested', pg.persona_suggested,
      'lead_status', pg.lead_status,
      'status_bucket', pg.status_bucket,
      'enrolled', pg.enrolled,
      'prior_customer', pg.prior_customer,
      'todo_state', pg.todo_state,
      'promise_due', pg.promise_due,
      'followup_on', pg.followup_on,
      'last_call_at', pg.last_call_at,
      'calls', pg.calls,
      'connected_calls', pg.connected_calls,
      'owner_name', pg.owner_name,
      'pod', pg.pod,
      'sort_key', pg.sort_key) order by pg.lead_id) filter (where pg.n <= v_n), '[]'::jsonb),
    count(*) filter (where pg.n <= v_n),
    max(pg.lead_id) filter (where pg.n <= v_n),
    coalesce(bool_or(pg.n > v_n), false)
  into v_rows, v_count, v_last, v_more
  from (
    -- one lead more than the page holds tells whether any matching lead is left after it
    select y.*, row_number() over (order by y.lead_id) as n
    from (
      select x.*
      from private.export_lead_rows(v, f.buckets, f.statuses, f.stages, f.todo, f.personas, f.enrolled,
                                    f.prior, f.pa, f.pod, w.lo, w.hi, w.none_only, r.today, r.sort, p_after,
                                    case when v_repeat then r.last_lead_id end) as x
      order by x.lead_id
      limit v_n + 1
    ) as y
  ) as pg;
  perform set_config('plan_cache_mode', v_pcm, true);

  if v_repeat then
    -- The lost page's range again. The leads beyond the lost answer's count are added (the count
    -- never goes down). v_more here means the cap cut the range: the run is then done and says more
    -- leads match. Otherwise a run goes on after the same lead, and a finished run stays finished.
    v_sent := r.rows_sent + greatest(0, v_count - r.last_page_rows);
    v_done := r.done or v_more;
    v_more := r.more_exist or v_more;
    update private.export_run x
       set rows_sent = v_sent,
           last_page_rows = greatest(x.last_page_rows, v_count),
           last_lead_id = case when v_more and not r.done then coalesce(v_last, x.last_lead_id)
                               else x.last_lead_id end,
           done = v_done,
           more_exist = v_more
     where x.export_id = r.export_id;
    v_next := case when not v_done then r.last_lead_id end;
  else
    v_sent := r.rows_sent + v_count;
    -- done when no matching lead is left after this page, or the cap is reached
    v_done := not v_more or v_sent >= r.cap;
    v_more := v_more and v_sent >= r.cap;
    update private.export_run x
       set rows_sent = v_sent,
           last_page_rows = v_count,
           pages = x.pages + 1,
           page_after = p_after,
           last_lead_id = coalesce(v_last, x.last_lead_id),
           done = v_done,
           more_exist = v_more
     where x.export_id = r.export_id;
    v_next := case when not v_done then v_last end;
  end if;

  -- Closing access-log rows ("finished"): when the run has just finished with a count different
  -- from the start row's (the run is closed with it, so this happens once), and again whenever the
  -- finished run's last page asked for again raises the count. The latest closing row of a run
  -- holds its count.
  if v_done and not r.closed then
    if v_sent <> r.planned then
      perform private.log_access(
        v, 'export', null,
        jsonb_build_object('kind', 'leads', 'export_id', r.export_id, 'stage', 'finished', 'sent', v_sent,
                           'planned', r.planned, 'cap', r.cap, 'more_exist', v_more),
        v_sent);
    end if;
    update private.export_run x set closed = true where x.export_id = r.export_id;
  elsif r.done and v_sent <> r.rows_sent then
    perform private.log_access(
      v, 'export', null,
      jsonb_build_object('kind', 'leads', 'export_id', r.export_id, 'stage', 'finished', 'sent', v_sent,
                         'planned', r.planned, 'cap', r.cap, 'more_exist', v_more),
      v_sent);
  end if;

  return jsonb_build_object('rows', v_rows, 'next_after', v_next, 'sent', v_sent, 'planned', r.planned,
                            'cap', r.cap, 'more_exist', v_more, 'repeated', v_repeat);
end
$$;

-- ---------------------------------------------------------------------------
-- api.export_lead_start
-- ---------------------------------------------------------------------------
-- Returns {export_id, today, generated_at}. A lead out of scope (or unknown) is not_found.
create function api.export_lead_start(p_lead_id text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_lead  private.lead%rowtype;
  v_now   timestamptz;
  v_today date;
  v_id    uuid;
begin
  v := private.current_access();
  perform private.rate_check(v, 'export');
  perform private.export_allowed(v);
  perform private.valid_lead_id(p_lead_id);

  select * into v_lead from private.lead l where l.lead_id = p_lead_id;
  if not found or not private.in_scope(v_lead, v) then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  v_now := private.now_ist() at time zone 'Asia/Kolkata';
  v_today := private.today_ist();
  perform private.export_settle(v_now);

  insert into private.export_run (user_id, app_role, kind, lead_id, today, planned, cap, started_at)
  values (v.user_id, v.app_role, 'lead', v_lead.lead_id, v_today, 1, 1, v_now)
  returning export_id into v_id;

  perform private.log_access(v, 'export', v_lead.lead_id,
                             jsonb_build_object('kind', 'lead', 'export_id', v_id), 1);

  return jsonb_build_object('export_id', v_id, 'today', v_today, 'generated_at', v_now);
end
$$;

revoke all on function api.export_leads_start(jsonb, text) from public, anon, authenticated, service_role;
revoke all on function api.export_leads_page(uuid, text) from public, anon, authenticated, service_role;
revoke all on function api.export_lead_start(text) from public, anon, authenticated, service_role;
grant execute on function api.export_leads_start(jsonb, text) to authenticated;
grant execute on function api.export_leads_page(uuid, text) to authenticated;
grant execute on function api.export_lead_start(text) to authenticated;

reset role;
