-- Down for 20261222002900_lead_retention: drops the six worker functions, the private rule
-- functions, the removal records (private.lead_retired), the retention_hold flag and the
-- call_list_done (lead_id) index. Leads already removed
-- stay removed (they were quiet and never analysed; the facts sync loads them again when they work
-- again). Switch HUB_RETENTION_MODE to off first: a worker with it on calls these functions.

set role hub_api;

drop function worker.clear_retired(text[]);
drop function worker.retired_among(text[]);
drop function worker.prune_india_ids();
drop function worker.retire_leads(text[], jsonb);
drop function worker.retention_preview(text[], jsonb);
drop function worker.retention_candidates(boolean, integer, jsonb);

drop function private.retention_scan(text[], date, integer, integer, integer, boolean);
drop function private.retention_held();
drop function private.retention_opts(jsonb);
drop function private.lead_is_working(date, date, date, integer, integer);

drop table private.lead_retired;

delete from private.app_flag where name = 'retention_hold';

drop index private.call_list_done_lead_id_idx;

reset role;
