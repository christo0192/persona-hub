-- The worker's login role and the only door it has to the data (design 5.5, 7.12, review B6).
--
-- hub_worker is a LOGIN role with no special powers. It has no usage on schema private and
-- cannot reach a private table directly. It reaches the tables it loads only through the views
-- in schema worker, which hub_api owns. A view runs with its owner's rights, and the owner of a
-- table is not subject to its row-level security, so the views pass the RLS wall of design 5.2
-- without adding any policy to a private table and without BYPASSRLS. What hub_worker may do
-- through each view is set by the grants below, column by column where it matters:
--   * facts columns of private.lead can be written; nothing else on that row can;
--   * only the codex_paused_until flag can be read or written;
--   * app_user, leadership_allowlist, admin_email, access_log, rate counters, promise marks
--     and every api function stay out of reach;
--   * the one function it may execute, worker.prune_retention(), deletes only expired rate
--     counters, access-log rows and insight history, by fixed periods, and takes no arguments.
--
-- The migration creates the role without a password. An operator sets one once per project:
--     alter role hub_worker password '<secret>';
-- and the worker reads its connection strings from HUB_DATABASE_URL (pooled, transaction mode)
-- and HUB_DATABASE_SESSION_URL (direct, session mode, for the single-instance lock).
--
-- Schema worker is not in the API's exposed schemas (supabase/config.toml: api, app).

do $$
begin
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'hub_worker') then
    create role hub_worker login nosuperuser nocreatedb nocreaterole noinherit noreplication nobypassrls;
  end if;
  -- A pre-existing hub_worker must have exactly these powers and belong to no other role.
  if exists (
    select 1 from pg_catalog.pg_roles r
    where r.rolname = 'hub_worker'
      and (r.rolsuper or r.rolcreatedb or r.rolcreaterole or r.rolreplication or r.rolbypassrls)
  ) then
    raise exception 'role hub_worker exists with more powers than a plain login; fix it before migrating';
  end if;
  if exists (
    select 1 from pg_catalog.pg_auth_members m
    join pg_catalog.pg_roles r on r.oid = m.member
    where r.rolname = 'hub_worker'
  ) then
    raise exception 'role hub_worker is a member of another role; fix it before migrating';
  end if;
end
$$;

create schema worker authorization hub_api;
revoke all on schema worker from public, anon, authenticated, service_role;
grant usage on schema worker to hub_worker;

set role hub_api;

-- ---------------------------------------------------------------------------
-- Columns the worker needs
-- ---------------------------------------------------------------------------

-- (The soft-delete columns of private.lead, missing_runs and removed_at, are created with the
-- table, because private.in_scope reads removed_at.)

-- The lead a job belongs to, so a claim can batch calls of one lead (design 7.9) and never
-- run two batches of the same lead at once.
-- retry_alone: the call's section of a batch answer was rejected, so its next attempt runs in a
-- batch of its own (design 7.9).
alter table private.analysis_job
  add column lead_id text check (lead_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  add column retry_alone boolean not null default false;
create index analysis_job_lead_ready_idx on private.analysis_job (lead_id)
  where state in ('queued', 'delayed', 'running');
create index analysis_job_lease_idx on private.analysis_job (lease_until)
  where state = 'running';

-- The source row's status (completed, no_transcript, failed), so a newer completed transcript
-- of the same call can be told apart from a failed one; and the source row's own call time
-- (the partition column, unreliable as a call time), so fetching the text later filters on
-- exactly the partitions that hold the row.
alter table private.transcript_seen
  add column transcript_status text check (length(transcript_status) <= 40),
  add column source_call_at timestamptz;
create index transcript_seen_open_lead_idx on private.transcript_seen (hubspot_id)
  where state in ('pending_lead', 'waiting_qualification');

-- ---------------------------------------------------------------------------
-- Views: the worker's only door
-- ---------------------------------------------------------------------------

-- A view defined as select * keeps the column list it had when it was created. Every column
-- the worker needs exists before this point; a later migration that adds a column to one of
-- these tables must recreate the view (worker/tests/db/test_db_access.py checks that every view
-- still matches its table).

-- Facts lane
create view worker.person as select * from private.person;
create view worker.owner_alias as select * from private.owner_alias;
create view worker.lead as select * from private.lead;
create view worker.india_lead_id as select * from private.india_lead_id;
create view worker.call as select * from private.call;
create view worker.activity_event as select * from private.activity_event;
create view worker.erasure_suppression as select * from private.erasure_suppression;
create view worker.work_calendar as select * from private.work_calendar;

-- Analysis lane: poller and queue
create view worker.transcript_seen as select * from private.transcript_seen;
create view worker.analysis_job as select * from private.analysis_job;
create view worker.app_flag as
  select * from private.app_flag where name = 'codex_paused_until'
  with local check option;

-- Analysis lane: results (written only by the analysis job)
create view worker.lead_persona as select * from private.lead_persona;
create view worker.lead_insight as select * from private.lead_insight;
create view worker.lead_insight_history as select * from private.lead_insight_history;
create view worker.lead_item as select * from private.lead_item;
create view worker.promise as select * from private.promise;
create view worker.objection_exchange as select * from private.objection_exchange;
create view worker.call_analysis as select * from private.call_analysis;

-- Bookkeeping
create view worker.sync_state as select * from private.sync_state;
create view worker.sync_run as select * from private.sync_run;

-- Reference statistics (schema app)
create view worker.persona as select * from app.persona;
create view worker.persona_stat as select * from app.persona_stat;
create view worker.approach_stat as select * from app.approach_stat;

revoke all on all tables in schema worker from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- Grants to hub_worker
-- ---------------------------------------------------------------------------

grant select on all tables in schema worker to hub_worker;

grant insert (email, name, pa_name, manager_email, manager_name_raw, level, role_hr, pod, is_active,
              hr_synced_at)
  on worker.person to hub_worker;
grant update (name, pa_name, manager_email, manager_name_raw, level, role_hr, pod, is_active, hr_synced_at)
  on worker.person to hub_worker;

grant insert (alias, person_id, source, updated_at) on worker.owner_alias to hub_worker;
grant update (person_id, source, updated_at) on worker.owner_alias to hub_worker;

grant insert (lead_id, sf_record_id, owner_name_raw, owner_person_id, manager_person_id, pod, lead_status,
              status_bucket, stage, entry_date, sale_date, enrolled, prior_customer, l10x, n_attempts,
              n_connected, first_attempt_at, last_attempt_at, last_connected_at, followup_on, recontact_on,
              role_domain, experience_band, city, channel, course, laid_off, missing_since, missing_runs,
              removed_at, row_hash, synced_at)
  on worker.lead to hub_worker;
grant update (sf_record_id, owner_name_raw, owner_person_id, manager_person_id, pod, lead_status,
              status_bucket, stage, entry_date, sale_date, enrolled, prior_customer, l10x, n_attempts,
              n_connected, first_attempt_at, last_attempt_at, last_connected_at, followup_on, recontact_on,
              role_domain, experience_band, city, channel, course, laid_off, missing_since, missing_runs,
              removed_at, row_hash, synced_at)
  on worker.lead to hub_worker;

grant insert (lead_id, in_working_set, seen_at) on worker.india_lead_id to hub_worker;
grant update (in_working_set, seen_at) on worker.india_lead_id to hub_worker;

grant insert (call_id, lead_id, pa_person_id, started_at, duration_ms, connected, connected_3min, call_no)
  on worker.call to hub_worker;
grant update (lead_id, pa_person_id, started_at, duration_ms, connected, connected_3min, call_no,
              transcript_id, transcript_source, analysis_state, state_changed_at)
  on worker.call to hub_worker;

grant insert (source, source_id, lead_id, occurred_at, kind, actor_person_id, title, detail)
  on worker.activity_event to hub_worker;
grant update (lead_id, occurred_at, kind, actor_person_id, title, detail)
  on worker.activity_event to hub_worker;

grant insert (call_id, transcript_id, hubspot_id, processing_timestamp, first_seen_at, state, reason,
              retries, closed_at, transcript_status, source_call_at)
  on worker.transcript_seen to hub_worker;
grant update (hubspot_id, processing_timestamp, state, reason, retries, closed_at, transcript_status,
              source_call_at)
  on worker.transcript_seen to hub_worker;

grant insert (call_id, transcript_id, lead_id, priority, state, next_attempt_at, created_at)
  on worker.analysis_job to hub_worker;
grant update (priority, state, worker_id, lease_until, attempts, next_attempt_at, last_error, batch_id,
              started_at, finished_at, retry_alone)
  on worker.analysis_job to hub_worker;

grant insert (name, value, updated_at) on worker.app_flag to hub_worker;
grant update (value, updated_at) on worker.app_flag to hub_worker;

grant insert (lane, source, watermark, detail, updated_at) on worker.sync_state to hub_worker;
grant update (watermark, detail, updated_at) on worker.sync_state to hub_worker;

grant insert (lane, started_at, status, rows) on worker.sync_run to hub_worker;
grant update (finished_at, status, rows, error) on worker.sync_run to hub_worker;

grant insert, update, delete on worker.lead_persona, worker.lead_insight, worker.lead_insight_history,
  worker.lead_item, worker.promise, worker.objection_exchange, worker.call_analysis,
  worker.persona_stat, worker.approach_stat
  to hub_worker;

-- ---------------------------------------------------------------------------
-- Retention the worker cannot reach through its views (design 5.2, 10.5)
-- ---------------------------------------------------------------------------

-- Deletes rate counters older than 2 days, access-log rows older than 90 days and insight
-- history superseded more than 30 days ago, and returns the counts. Fixed periods and no
-- arguments: the caller decides nothing about what is deleted. Security definer as hub_api
-- (the tables' owner), executable by hub_worker only (the nightly housekeeping).
create function worker.prune_retention()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_rate    bigint;
  v_log     bigint;
  v_history bigint;
begin
  delete from private.rate_counter c where c.minute < now() - interval '2 days';
  get diagnostics v_rate = row_count;
  delete from private.access_log a where a.at < now() - interval '90 days';
  get diagnostics v_log = row_count;
  delete from private.lead_insight_history h where h.superseded_at < now() - interval '30 days';
  get diagnostics v_history = row_count;
  return jsonb_build_object('rate_counter', v_rate, 'access_log', v_log, 'lead_insight_history', v_history);
end
$$;

revoke all on function worker.prune_retention() from public, anon, authenticated, service_role;
grant execute on function worker.prune_retention() to hub_worker;

reset role;
