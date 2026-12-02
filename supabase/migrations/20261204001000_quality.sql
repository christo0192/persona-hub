-- The weekly quality audit after launch (design 7.8): one table in schema private, reached by the
-- worker only through its view in schema worker, and its retention added to the nightly prune.
--
--   private.quality_audit      one row per re-read call of a weekly audit sample: what was compared
--                              and the agreement flags and counts. No text: no quote, summary, story
--                              or transcript of the re-read is stored, only codes and counts. The
--                              re-read never changes a lead and is never shown in the app.
--   worker.quality_audit       the worker's view: select and insert only (hub_worker).
--   worker.prune_retention()   replaced: the same three deletes as before, plus audit rows older
--                              than 90 days (the rolling measures read the last 4 weeks).
--
-- Nothing here is executable or readable by anon, authenticated or service_role.

set role hub_api;

create table private.quality_audit (
  audit_id           bigint generated always as identity primary key,
  -- the Monday (IST) of the week whose sample the row belongs to
  audit_week         date not null,
  call_id            text not null references private.call (call_id) on delete cascade,
  lead_id            text not null references private.lead (lead_id) on delete cascade,
  audited_at         timestamptz not null default now(),
  -- the call_analysis version the re-read is compared with
  analysis_version   integer check (analysis_version >= 1),
  -- the lead's stored persona or group when picked: the stratum of the sample
  stratum            text not null check (stratum ~ '^(P[0-9]{2}|PROV|NCP|LOG|NMP|INSUF|NONE)$'),
  model              text check (length(model) <= 100),
  effort             text check (effort in ('minimal', 'low', 'medium', 'high', 'xhigh')),
  outcome            text not null check (outcome in ('ready', 'no_transcript', 'not_eligible',
                                                      'masking_refused', 'retry', 'failed')),
  persona_stored     text check (persona_stored ~ '^(P[0-9]{2}|PROV|NCP|LOG|NMP|INSUF)$'),
  persona_reread     text check (persona_reread ~ '^(P[0-9]{2}|PROV|NCP|LOG|NMP|INSUF)$'),
  persona_agrees     boolean,
  objections_stored  integer check (objections_stored >= 0),
  objections_reread  integer check (objections_reread >= 0),
  objections_matched integer check (objections_matched >= 0),
  promises_stored    integer check (promises_stored >= 0),
  promises_reread    integer check (promises_reread >= 0),
  promises_matched   integer check (promises_matched >= 0),
  quotes_checked     integer check (quotes_checked >= 0),
  quotes_passed      integer check (quotes_passed >= 0),
  -- the model run's token counts (input, cached input, output, reasoning)
  tokens             jsonb not null default '{}'::jsonb check (jsonb_typeof(tokens) = 'object'),
  unique (audit_week, call_id)
);
create index quality_audit_audited_at_idx on private.quality_audit (audited_at);
create index quality_audit_call_id_idx on private.quality_audit (call_id);
create index quality_audit_lead_id_idx on private.quality_audit (lead_id);

alter table private.quality_audit enable row level security;
revoke all on private.quality_audit from public, anon, authenticated, service_role;

comment on table private.quality_audit is
  'Weekly drift audit (design 7.8): per re-read call, the codes and counts compared, never text. '
  'Never shown in the app, never changes a lead. Kept 90 days (worker.prune_retention).';

create view worker.quality_audit as select * from private.quality_audit;
revoke all on worker.quality_audit from public, anon, authenticated, service_role;
grant select on worker.quality_audit to hub_worker;
grant insert (audit_week, call_id, lead_id, audited_at, analysis_version, stratum, model, effort, outcome,
              persona_stored, persona_reread, persona_agrees, objections_stored, objections_reread,
              objections_matched, promises_stored, promises_reread, promises_matched, quotes_checked,
              quotes_passed, tokens)
  on worker.quality_audit to hub_worker;

-- The retention prune with the audit rows added. Same fixed periods as before for the other
-- tables, no arguments; security definer as hub_api, executable by hub_worker only (the grants
-- of the function created in 20261202000600 are kept by create or replace).
create or replace function worker.prune_retention()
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
  v_audit   bigint;
begin
  delete from private.rate_counter c where c.minute < now() - interval '2 days';
  get diagnostics v_rate = row_count;
  delete from private.access_log a where a.at < now() - interval '90 days';
  get diagnostics v_log = row_count;
  delete from private.lead_insight_history h where h.superseded_at < now() - interval '30 days';
  get diagnostics v_history = row_count;
  delete from private.quality_audit q where q.audited_at < now() - interval '90 days';
  get diagnostics v_audit = row_count;
  return jsonb_build_object('rate_counter', v_rate, 'access_log', v_log, 'lead_insight_history', v_history,
                            'quality_audit', v_audit);
end
$$;

revoke all on function worker.prune_retention() from public, anon, authenticated, service_role;
grant execute on function worker.prune_retention() to hub_worker;

reset role;
