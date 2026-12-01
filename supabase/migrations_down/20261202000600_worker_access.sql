-- Down for 20261202000600_worker_access.sql (drops the worker views, the added columns and,
-- when nothing else in the cluster depends on it, the hub_worker role).

drop view if exists worker.approach_stat;
drop view if exists worker.persona_stat;
drop view if exists worker.persona;
drop view if exists worker.sync_run;
drop view if exists worker.sync_state;
drop view if exists worker.call_analysis;
drop view if exists worker.objection_exchange;
drop view if exists worker.promise;
drop view if exists worker.lead_item;
drop view if exists worker.lead_insight_history;
drop view if exists worker.lead_insight;
drop view if exists worker.lead_persona;
drop view if exists worker.app_flag;
drop view if exists worker.analysis_job;
drop view if exists worker.transcript_seen;
drop view if exists worker.work_calendar;
drop view if exists worker.erasure_suppression;
drop view if exists worker.activity_event;
drop view if exists worker.call;
drop view if exists worker.india_lead_id;
drop view if exists worker.lead;
drop view if exists worker.owner_alias;
drop view if exists worker.person;
drop schema if exists worker;

drop index if exists private.transcript_seen_open_lead_idx;
alter table if exists private.transcript_seen
  drop column if exists source_call_at,
  drop column if exists transcript_status;

drop index if exists private.analysis_job_lease_idx;
drop index if exists private.analysis_job_lead_ready_idx;
alter table if exists private.analysis_job drop column if exists lead_id;

alter table if exists private.lead
  drop column if exists removed_at,
  drop column if exists missing_runs;

-- The role is cluster-wide. It is dropped only when nothing in another database still
-- depends on it.
do $$
begin
  drop role if exists hub_worker;
exception when dependent_objects_still_exist then
  raise notice 'hub_worker still has privileges in another database; role kept';
end
$$;
