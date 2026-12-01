-- Tables (design section 5.1). Created as hub_api so hub_api owns them.
-- Every private table has RLS enabled and no policies: a second wall behind the
-- schema grants. Only security-definer functions owned by hub_api read them.

set role hub_api;

-- ---------------------------------------------------------------------------
-- People and access
-- ---------------------------------------------------------------------------

create table private.person (
  email            text primary key
                   check (email = lower(email) and email ~ '^[^@[:space:]]+@[^@[:space:]]+$'),
  person_id        bigint generated always as identity,
  name             text not null check (length(name) between 1 and 200),
  pa_name          text check (length(pa_name) <= 200),
  manager_email    text check (manager_email = lower(manager_email)),
  manager_name_raw text check (length(manager_name_raw) <= 200),
  level            text check (length(level) <= 20),
  role_hr          text check (length(role_hr) <= 100),
  pod              text check (length(pod) <= 100),
  is_active        boolean not null default true,
  hr_synced_at     timestamptz not null default now(),
  constraint person_person_id_key unique (person_id)
);
create index person_manager_email_idx on private.person (manager_email);

create table private.owner_alias (
  alias      text primary key check (length(alias) between 1 and 200),
  person_id  bigint not null references private.person (person_id) on delete cascade,
  source     text not null check (source in ('hr_name', 'pa_name', 'sf_owner_id', 'manual')),
  updated_at timestamptz not null default now()
);
create index owner_alias_person_id_idx on private.owner_alias (person_id);

create table private.app_user (
  user_id           uuid primary key,
  email             text not null
                    check (email = lower(email) and email ~ '^[^@[:space:]]+@[^@[:space:]]+$'),
  person_id         bigint references private.person (person_id) on delete set null,
  -- app_role and is_active are the values found at the last sign-in, for display.
  -- Access decisions re-resolve them on every call (private.current_access).
  app_role          text not null default 'none'
                    check (app_role in ('pa', 'manager', 'leadership', 'admin', 'none')),
  pod               text,
  resolved_from     text check (resolved_from in
                      ('admin_list', 'leadership_allowlist', 'hr', 'hr_inactive', 'not_found', 'domain')),
  resolved_at       timestamptz,
  is_active         boolean not null default false,
  disabled_by_admin boolean not null default false,
  disabled_at       timestamptz,
  disabled_by       uuid,
  created_at        timestamptz not null default now(),
  constraint app_user_email_key unique (email),
  constraint app_user_disabled_consistent check (disabled_by_admin = (disabled_at is not null))
);
create index app_user_person_id_idx on private.app_user (person_id);

create table private.leadership_allowlist (
  email    text primary key
           check (email = lower(email) and email ~ '^[^@[:space:]]+@[^@[:space:]]+$'),
  added_by text not null,
  added_at timestamptz not null default now(),
  note     text check (length(note) <= 500)
);

-- The fixed admin list (design section 6). Held in a table that no api function edits;
-- only an operator with direct database access changes it.
create table private.admin_email (
  email    text primary key
           check (email = lower(email) and email ~ '^[^@[:space:]]+@[^@[:space:]]+$'),
  added_at timestamptz not null default now(),
  note     text check (length(note) <= 500)
);

-- ---------------------------------------------------------------------------
-- Leads and everything about a lead
-- ---------------------------------------------------------------------------

create table private.lead (
  lead_id           text primary key check (lead_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  sf_record_id      text check (sf_record_id ~ '^[A-Za-z0-9]{15,18}$'),
  owner_name_raw    text check (length(owner_name_raw) <= 200),
  owner_person_id   bigint references private.person (person_id) on delete set null,
  manager_person_id bigint references private.person (person_id) on delete set null,
  pod               text check (length(pod) <= 100),
  lead_status       text check (length(lead_status) <= 200),
  status_bucket     text not null check (status_bucket in ('dcd', 'fu', 'int', 'ni', 'other')),
  stage             text not null
                    check (stage in ('new', 'followup', 'rte', 'later', 'lost', 'archived', 'enrolled')),
  entry_date        date,
  sale_date         date,
  enrolled          boolean not null default false,
  prior_customer    boolean not null default false,
  l10x              boolean not null default false,
  n_attempts        integer not null default 0 check (n_attempts >= 0),
  n_connected       integer not null default 0 check (n_connected >= 0),
  first_attempt_at  timestamptz,
  last_attempt_at   timestamptz,
  last_connected_at timestamptz,
  -- Callback and re-contact dates from the CRM, when it holds them (null until confirmed).
  followup_on       date,
  recontact_on      date,
  role_domain       text check (length(role_domain) <= 200),
  experience_band   text check (length(experience_band) <= 100),
  city              text check (length(city) <= 200),
  channel           text check (length(channel) <= 200),
  course            text check (length(course) <= 200),
  -- The lead form says the lead was laid off (a facts column; the persona rule's lead-form step).
  laid_off          boolean not null default false,
  missing_since     timestamptz,
  -- Soft delete of design 4.5: consecutive successful facts runs a lead was missing from the
  -- source, and when it was confirmed gone. Rows are never hard-deleted by the sync, because a
  -- delete would cascade to the lead's analysis. A lead with removed_at set is out of every
  -- user's scope (private.in_scope).
  missing_runs      smallint not null default 0 check (missing_runs >= 0),
  removed_at        timestamptz,
  row_hash          text check (length(row_hash) <= 128),
  synced_at         timestamptz not null default now()
);
create index lead_owner_bucket_idx on private.lead (owner_person_id, status_bucket, last_connected_at);
create index lead_manager_bucket_idx on private.lead (manager_person_id, status_bucket);
create index lead_pod_bucket_idx on private.lead (pod, status_bucket);
create index lead_lead_id_trgm_idx on private.lead using gin (lead_id extensions.gin_trgm_ops);

create table private.lead_persona (
  lead_id           text primary key references private.lead (lead_id) on delete cascade,
  -- A persona code, or a group code of leads not counted in a persona: PROV (best fit,
  -- provisional), NCP (no clear persona), LOG (logistics only), NMP (no matching persona),
  -- INSUF (no anchor and no best-fit hint yet).
  persona_code      text check (persona_code ~ '^(P[0-9]{2}|PROV|NCP|LOG|NMP|INSUF)$'),
  persona_suggested text check (persona_suggested ~ '^P[0-9]{2}$'),
  placement         jsonb not null default '{}'::jsonb check (jsonb_typeof(placement) = 'object'),
  qualified_at      timestamptz,
  method            text check (method ~ '^[a-z0-9_]{1,64}$'),
  rules_version     text check (length(rules_version) <= 40),
  changed_at        timestamptz not null default now()
);
create index lead_persona_persona_code_idx on private.lead_persona (persona_code);

create table private.india_lead_id (
  lead_id        text primary key check (lead_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  in_working_set boolean not null default false,
  seen_at        timestamptz not null default now()
);

create table private.transcript_seen (
  call_id              text not null check (length(call_id) between 1 and 64),
  transcript_id        text not null check (length(transcript_id) between 1 and 128),
  hubspot_id           text check (length(hubspot_id) <= 64),
  processing_timestamp timestamptz,
  first_seen_at        timestamptz not null default now(),
  state                text not null check (state in
                         ('job_created', 'pending_lead', 'waiting_qualification', 'not_eligible', 'closed')),
  reason               text check (length(reason) <= 500),
  retries              integer not null default 0 check (retries >= 0),
  closed_at            timestamptz,
  primary key (call_id, transcript_id)
);
create index transcript_seen_open_state_idx on private.transcript_seen (state)
  where state in ('pending_lead', 'waiting_qualification');

create table private.analysis_job (
  call_id         text not null check (length(call_id) between 1 and 64),
  transcript_id   text not null check (length(transcript_id) between 1 and 128),
  priority        smallint not null default 2 check (priority between 1 and 3),
  state           text not null default 'queued'
                  check (state in ('queued', 'running', 'done', 'delayed', 'failed', 'skipped')),
  worker_id       text check (length(worker_id) <= 100),
  lease_until     timestamptz,
  attempts        integer not null default 0 check (attempts >= 0),
  next_attempt_at timestamptz not null default now(),
  last_error      text check (length(last_error) <= 4000),
  batch_id        text check (length(batch_id) <= 100),
  created_at      timestamptz not null default now(),
  started_at      timestamptz,
  finished_at     timestamptz,
  primary key (call_id, transcript_id),
  constraint analysis_job_running_has_lease check (state <> 'running' or lease_until is not null)
);
create index analysis_job_ready_idx on private.analysis_job (priority, next_attempt_at)
  where state in ('queued', 'delayed');

create table private.lead_insight (
  lead_id          text primary key references private.lead (lead_id) on delete cascade,
  card             jsonb not null check (jsonb_typeof(card) = 'object'),
  placement        jsonb check (jsonb_typeof(placement) = 'object'),
  search_tsv       tsvector generated always as
                   (jsonb_to_tsvector('simple'::regconfig, card, '["string"]'::jsonb)) stored,
  model            text check (length(model) <= 100),
  prompt_version   text check (length(prompt_version) <= 40),
  taxonomy_version text check (length(taxonomy_version) <= 40),
  rules_version    text check (length(rules_version) <= 40),
  source_calls     text[] not null default '{}',
  analysed_through timestamptz,
  analysed_at      timestamptz not null default now()
);
create index lead_insight_search_tsv_idx on private.lead_insight using gin (search_tsv);

-- The previous lead card, kept for 30 days after a newer analysis replaced it (design 4.5, 10.5).
create table private.lead_insight_history (
  lead_id       text not null references private.lead (lead_id) on delete cascade,
  analysed_at   timestamptz not null,
  card          jsonb not null,
  placement     jsonb,
  -- when the card was replaced; the 30-day retention counts from here
  superseded_at timestamptz not null default now(),
  primary key (lead_id, analysed_at)
);
create index lead_insight_history_superseded_idx on private.lead_insight_history (superseded_at);

create table private.promise (
  lead_id             text not null references private.lead (lead_id) on delete cascade,
  promise_key         text not null check (promise_key ~ '^[A-Za-z0-9_.:-]{1,80}$'),
  made_by             text not null check (made_by in ('advisor', 'lead')),
  what                text not null check (length(what) between 1 and 1000),
  quote               text check (length(quote) <= 4000),
  call_id             text check (length(call_id) <= 64),
  call_no             integer check (call_no >= 1),
  minute              numeric(6, 1) check (minute >= 0),
  made_on             date not null,
  due_on              date,
  due_source          text not null check (due_source in ('stated', 'default_2_working_days')),
  resolved_by_call_id text check (length(resolved_by_call_id) <= 64),
  state               text not null default 'open' check (state in ('open', 'kept_in_call', 'superseded')),
  primary key (lead_id, promise_key),
  constraint promise_due_source_consistent check ((due_source = 'stated') = (due_on is not null))
);
-- Lookups by lead are served by the primary key (lead_id first).
create index promise_open_due_idx on private.promise (due_on) where state = 'open';

create table private.promise_mark (
  lead_id     text not null,
  promise_key text not null,
  marked_by   uuid not null,
  marked_at   timestamptz not null default now(),
  mark        text not null check (mark in ('sent', 'not_needed')),
  primary key (lead_id, promise_key),
  foreign key (lead_id, promise_key) references private.promise (lead_id, promise_key) on delete cascade
);

create table private.call (
  call_id           text primary key check (call_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  call_id_kind      text generated always as
                    (case when call_id like '00T%' then 'sf_task' else 'other' end) stored,
  lead_id           text not null references private.lead (lead_id) on delete cascade,
  pa_person_id      bigint references private.person (person_id) on delete set null,
  started_at        timestamptz not null,
  duration_ms       bigint check (duration_ms >= 0),
  connected         boolean not null default false,
  connected_3min    boolean not null default false,
  transcript_id     text check (length(transcript_id) <= 128),
  transcript_source text check (transcript_source in ('bq_transcript')),
  -- not_eligible: the transcript was read but the call is not analysed (too short after
  -- masking, or made after the sale date).
  analysis_state    text not null default 'logged' check (analysis_state in
                      ('logged', 'waiting_transcript', 'analysing', 'ready', 'no_transcript', 'not_eligible',
                       'failed')),
  state_changed_at  timestamptz not null default now(),
  call_no           integer check (call_no >= 1)
);
create index call_lead_started_idx on private.call (lead_id, started_at desc);
create index call_pa_started_idx on private.call (pa_person_id, started_at desc);
create index call_started_idx on private.call (started_at desc, call_id desc);
create index call_analysis_pending_idx on private.call (analysis_state)
  where analysis_state in ('waiting_transcript', 'analysing', 'failed');

create table private.call_analysis (
  call_id           text not null references private.call (call_id) on delete cascade,
  version           integer not null check (version >= 1),
  lead_id           text not null references private.lead (lead_id) on delete cascade,
  card              jsonb not null check (jsonb_typeof(card) = 'object'),
  persona_before    text check (persona_before ~ '^(P[0-9]{2}|PROV|NCP|LOG|NMP|INSUF)$'),
  persona_after     text check (persona_after ~ '^(P[0-9]{2}|PROV|NCP|LOG|NMP|INSUF)$'),
  model             text check (length(model) <= 100),
  prompt_version    text check (length(prompt_version) <= 40),
  rules_version     text check (length(rules_version) <= 40),
  transcript_source text check (transcript_source in ('bq_transcript')),
  timings           jsonb check (jsonb_typeof(timings) = 'object'),
  checks            jsonb check (jsonb_typeof(checks) = 'object'),
  created_at        timestamptz not null default now(),
  primary key (call_id, version)
);
create index call_analysis_lead_id_idx on private.call_analysis (lead_id);

create table private.lead_item (
  item_id         text primary key check (item_id ~ '^[A-Za-z0-9_.:-]{1,120}$'),
  lead_id         text not null references private.lead (lead_id) on delete cascade,
  call_id         text check (length(call_id) <= 64),
  call_started_at timestamptz,
  kind            text not null check (kind in ('pain', 'motivation', 'gap', 'outcome', 'objection', 'question')),
  -- null for questions and for items the read could not code
  category        text check (category ~ '^[A-Z][A-Z0-9_]{1,31}$'),
  quote           text check (length(quote) <= 4000),
  minute          numeric(6, 1) check (minute >= 0),
  is_primary      boolean not null default false,
  method          text not null check (method ~ '^[a-z0-9_]{1,64}$'),
  provisional     boolean not null default false,
  -- one line on what the item says (masked, from the read)
  what            text check (length(what) <= 1000),
  -- whose words the item rests on: stated (the lead's own words), confirmed_summary (an
  -- advisor's summary the lead confirmed), advisor_turn (the quote lies in an advisor's turn).
  -- Only stated items feed the persona rule by default.
  source          text not null default 'stated'
                  check (source in ('stated', 'confirmed_summary', 'advisor_turn')),
  -- small per-kind facts (speaker, outcome, answered, gap source); no free text from the call
  -- beyond masked quotes
  detail          jsonb not null default '{}'::jsonb check (jsonb_typeof(detail) = 'object')
);
create index lead_item_lead_id_idx on private.lead_item (lead_id);
create index lead_item_category_idx on private.lead_item (category);

create table private.activity_event (
  source          text not null check (source in ('transcript', 'salesforce', 'persona_hub')),
  source_id       text not null check (length(source_id) between 1 and 128),
  lead_id         text not null references private.lead (lead_id) on delete cascade,
  occurred_at     timestamptz not null,
  kind            text not null check (kind in
                    ('call_logged', 'task', 'email', 'status_change', 'owner_change', 'attempts_day',
                     'persona_change')),
  actor_person_id bigint references private.person (person_id) on delete set null,
  title           text check (length(title) <= 500),
  detail          jsonb not null default '{}'::jsonb check (jsonb_typeof(detail) = 'object'),
  primary key (source, source_id)
);
create index activity_event_lead_occurred_idx on private.activity_event (lead_id, occurred_at desc);

create table private.objection_exchange (
  exchange_id           text primary key check (exchange_id ~ '^[A-Za-z0-9_.:-]{1,120}$'),
  lead_id               text not null references private.lead (lead_id) on delete cascade,
  call_id               text check (length(call_id) <= 64),
  persona_code          text check (persona_code ~ '^(P[0-9]{2}|PROV|NCP|LOG|NMP|INSUF)$'),
  objection_theme      text not null check (objection_theme ~ '^[A-Z][A-Z0-9_]{1,31}$'),
  lead_quote            text check (length(lead_quote) <= 4000),
  advisor_reply_summary text check (length(advisor_reply_summary) <= 4000),
  advisor_turn          text check (length(advisor_turn) <= 8000),
  outcome               text check (outcome in ('advanced', 'pushback', 'neutral', 'unanswered')),
  approach_code         text check (approach_code ~ '^[A-Z][A-Z0-9_]{1,31}$'),
  before_sale           boolean,
  lead_enrolled         boolean
);
create index objection_exchange_persona_theme_idx on private.objection_exchange (persona_code, objection_theme);
create index objection_exchange_approach_idx on private.objection_exchange (approach_code);
create index objection_exchange_lead_id_idx on private.objection_exchange (lead_id);

-- ---------------------------------------------------------------------------
-- Calendar, counters, flags, logs, sync bookkeeping
-- ---------------------------------------------------------------------------

create table private.work_calendar (
  day            date primary key,
  is_working_day boolean not null,
  note           text check (length(note) <= 200)
);

-- Prefilled with Monday to Friday as working days (design 5.6). Holidays and working
-- Saturdays are edited through api.admin_set_work_day.
insert into private.work_calendar (day, is_working_day)
select d::date, extract(isodow from d) < 6
from generate_series(date '2024-01-01', date '2030-12-31', interval '1 day') as g (d);

create table private.rate_limit (
  action   text primary key check (action in ('list', 'search', 'home', 'open', 'calls', 'mark', 'fresh', 'admin')),
  per_hour integer not null check (per_hour > 0)
);

-- Limits per user per hour (design 5.2). open_lead, lead_activity and call_card share 'open'.
insert into private.rate_limit (action, per_hour) values
  ('list', 600), ('search', 300), ('home', 600), ('open', 300),
  ('calls', 600), ('mark', 300), ('fresh', 600), ('admin', 300);

create table private.rate_counter (
  user_id uuid not null,
  action  text not null references private.rate_limit (action),
  minute  timestamptz not null check (minute = date_trunc('minute', minute)),
  n       integer not null default 0 check (n >= 0),
  primary key (user_id, action, minute)
);
create index rate_counter_minute_idx on private.rate_counter (minute);

create table private.app_flag (
  name       text primary key check (name ~ '^[a-z][a-z0-9_]{0,62}$'),
  value      jsonb not null,
  updated_at timestamptz not null default now()
);

-- allowed_email_domain stays null until it is set at provisioning; while it is null
-- every sign-in is refused. clock_override is a test and staging aid only.
insert into private.app_flag (name, value) values
  ('maintenance', 'false'::jsonb),
  ('allowed_email_domain', 'null'::jsonb),
  ('require_hd_claim', 'false'::jsonb),
  ('signin_providers', '["google"]'::jsonb);

create table private.access_log (
  id            bigint generated always as identity primary key,
  user_id       uuid,
  app_role      text check (app_role in ('pa', 'manager', 'leadership', 'admin', 'none')),
  action        text not null check (action in
                  ('list', 'search', 'open_lead', 'lead_activity', 'call_card', 'mark_promise',
                   'export', 'signin', 'admin')),
  lead_id       text,
  filters       jsonb,
  rows_returned integer check (rows_returned >= 0),
  at            timestamptz not null default now()
);
create index access_log_at_idx on private.access_log (at);
create index access_log_user_at_idx on private.access_log (user_id, at);

create table private.sync_state (
  lane       text not null check (lane in ('facts', 'analysis', 'housekeeping')),
  source     text not null check (source ~ '^[a-z][a-z0-9_]{0,62}$'),
  watermark  timestamptz,
  detail     jsonb not null default '{}'::jsonb,
  updated_at timestamptz not null default now(),
  primary key (lane, source)
);

create table private.sync_run (
  run_id      bigint generated always as identity primary key,
  lane        text not null check (lane in ('facts', 'analysis', 'housekeeping')),
  started_at  timestamptz not null default now(),
  finished_at timestamptz,
  status      text not null default 'running' check (status in ('running', 'ok', 'failed')),
  rows        jsonb not null default '{}'::jsonb,
  error       text check (length(error) <= 4000),
  constraint sync_run_finished_consistent check ((status = 'running') = (finished_at is null))
);
create index sync_run_lane_started_idx on private.sync_run (lane, started_at desc);

create table private.erasure_suppression (
  lead_id      text primary key check (lead_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  requested_at timestamptz not null default now(),
  requested_by text not null
);

-- ---------------------------------------------------------------------------
-- Reference tables (schema app): no lead-level text
-- ---------------------------------------------------------------------------

create table app.persona (
  pid                 text primary key check (pid ~ '^P[0-9]{2}$'),
  name                text not null check (length(name) between 1 and 200),
  one_liner           text check (length(one_liner) <= 1000),
  rule                text check (length(rule) <= 2000),
  discovery_questions jsonb not null default '[]'::jsonb check (jsonb_typeof(discovery_questions) = 'array'),
  how_to_sell         jsonb not null default '[]'::jsonb check (jsonb_typeof(how_to_sell) = 'array'),
  tier                text check (length(tier) <= 40)
);

create table app.persona_stat (
  pid   text not null references app.persona (pid) on delete cascade,
  as_of date not null,
  stats jsonb not null check (jsonb_typeof(stats) = 'object'),
  primary key (pid, as_of)
);

create table app.approach_stat (
  pid                  text not null references app.persona (pid) on delete cascade,
  objection_theme      text not null check (objection_theme ~ '^[A-Z][A-Z0-9_]{1,31}$'),
  approach_code        text not null check (approach_code ~ '^[A-Z][A-Z0-9_]{1,31}$'),
  as_of                date not null,
  leads                integer not null check (leads >= 0),
  enrolled             integer not null check (enrolled >= 0 and enrolled <= leads),
  rate                 numeric(6, 4) check (rate between 0 and 1),
  rate_low             numeric(6, 4) check (rate_low between 0 and 1),
  rate_high            numeric(6, 4) check (rate_high between 0 and 1),
  gate_passed          boolean not null default false,
  example_exchange_ids text[] not null default '{}',
  primary key (pid, objection_theme, approach_code, as_of)
);

create table app.program_fact (
  fact_id     bigint generated always as identity primary key,
  topic       text not null check (topic ~ '^[a-z][a-z0-9_]{0,62}$'),
  text        text not null check (length(text) between 1 and 4000),
  value       jsonb,
  valid_from  timestamptz not null default now(),
  valid_to    timestamptz,
  approved_by text,
  approved_at timestamptz,
  version     integer not null default 1 check (version >= 1),
  constraint program_fact_valid_range check (valid_to is null or valid_to > valid_from)
);
create index program_fact_topic_idx on app.program_fact (topic);

create table app.playbook_snippet (
  snippet_id            bigint generated always as identity primary key,
  pid                   text references app.persona (pid) on delete cascade,
  trigger_kind          text not null check (trigger_kind in ('pain', 'objection', 'motivation')),
  trigger_code          text not null check (trigger_code ~ '^[A-Z][A-Z0-9_]{1,31}$'),
  text                  text not null check (length(text) between 1 and 4000),
  fact_ids              bigint[] not null default '{}',
  evidence_exchange_ids text[] not null default '{}',
  evidence_n            integer check (evidence_n >= 0),
  evidence_enrolled     integer check (evidence_enrolled >= 0),
  approved_by           text,
  approved_at           timestamptz,
  version               integer not null default 1 check (version >= 1),
  active                boolean not null default false
);
create index playbook_snippet_trigger_idx on app.playbook_snippet (pid, trigger_kind, trigger_code) where active;

-- ---------------------------------------------------------------------------
-- Row-level security and grants
-- ---------------------------------------------------------------------------

alter table private.person enable row level security;
alter table private.owner_alias enable row level security;
alter table private.app_user enable row level security;
alter table private.leadership_allowlist enable row level security;
alter table private.admin_email enable row level security;
alter table private.lead enable row level security;
alter table private.lead_persona enable row level security;
alter table private.india_lead_id enable row level security;
alter table private.transcript_seen enable row level security;
alter table private.analysis_job enable row level security;
alter table private.lead_insight enable row level security;
alter table private.lead_insight_history enable row level security;
alter table private.promise enable row level security;
alter table private.promise_mark enable row level security;
alter table private.call enable row level security;
alter table private.call_analysis enable row level security;
alter table private.lead_item enable row level security;
alter table private.activity_event enable row level security;
alter table private.objection_exchange enable row level security;
alter table private.work_calendar enable row level security;
alter table private.rate_limit enable row level security;
alter table private.rate_counter enable row level security;
alter table private.app_flag enable row level security;
alter table private.access_log enable row level security;
alter table private.sync_state enable row level security;
alter table private.sync_run enable row level security;
alter table private.erasure_suppression enable row level security;

alter table app.persona enable row level security;
alter table app.persona_stat enable row level security;
alter table app.approach_stat enable row level security;
alter table app.program_fact enable row level security;
alter table app.playbook_snippet enable row level security;

revoke all on all tables in schema private from public, anon, authenticated, service_role;
revoke all on all sequences in schema private from public, anon, authenticated, service_role;
revoke all on all tables in schema app from public, anon, authenticated, service_role;
revoke all on all sequences in schema app from public, anon, authenticated, service_role;

-- Reference tables: select only, for signed-in users, filtered by the policies created
-- with app.can_read_reference() in the next migration.
grant select on app.persona, app.persona_stat, app.approach_stat, app.program_fact, app.playbook_snippet
  to authenticated;

reset role;
