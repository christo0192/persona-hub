-- Down for 20261202000200_tables.sql (drops every table and the data in it)

drop table if exists app.playbook_snippet;
drop table if exists app.program_fact;
drop table if exists app.approach_stat;
drop table if exists app.persona_stat;
drop table if exists app.persona;

drop table if exists private.erasure_suppression;
drop table if exists private.sync_run;
drop table if exists private.sync_state;
drop table if exists private.access_log;
drop table if exists private.app_flag;
drop table if exists private.rate_counter;
drop table if exists private.rate_limit;
drop table if exists private.work_calendar;
drop table if exists private.objection_exchange;
drop table if exists private.activity_event;
drop table if exists private.lead_item;
drop table if exists private.call_analysis;
drop table if exists private.call;
drop table if exists private.promise_mark;
drop table if exists private.promise;
drop table if exists private.lead_insight_history;
drop table if exists private.lead_insight;
drop table if exists private.analysis_job;
drop table if exists private.transcript_seen;
drop table if exists private.india_lead_id;
drop table if exists private.lead_persona;
drop table if exists private.lead;
drop table if exists private.admin_email;
drop table if exists private.leadership_allowlist;
drop table if exists private.app_user;
drop table if exists private.owner_alias;
drop table if exists private.person;
