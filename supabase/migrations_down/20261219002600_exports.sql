-- Down for 20261219002600_exports: drops the three export functions, their private helpers, the
-- run table with its rows (operational state only), the flags export_roles and export_max_rows,
-- the rate action export with its counters, and puts back the rate-limit action list of
-- 20261213002000. The access-log rows the exports wrote stay (action export existed before).
-- Roll the web back first: a web whose export buttons call these functions gets an error without them.

set role hub_api;

drop function api.export_lead_start(text);
drop function api.export_leads_page(uuid, text);
drop function api.export_leads_start(jsonb, text);

drop function private.export_lead_rows(
  private.access_ctx, text[], text[], text[], text, text[], boolean, boolean, bigint, text, date, date, boolean,
  date, text, text, text);
drop function private.export_allowed(private.access_ctx);
drop function private.export_settle(timestamptz);
drop function private.lead_list_filters(jsonb);

drop table private.export_run;

delete from private.app_flag where name in ('export_roles', 'export_max_rows');

delete from private.rate_counter where action = 'export';
delete from private.rate_limit where action = 'export';
alter table private.rate_limit drop constraint rate_limit_action_check;
alter table private.rate_limit add constraint rate_limit_action_check check (action in
  ('list', 'search', 'home', 'open', 'calls', 'mark', 'fresh', 'admin', 'me', 'options', 'persona',
   'chat', 'chat_poll', 'chat_read'));

reset role;
