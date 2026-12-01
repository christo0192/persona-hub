-- Down for 20261202000400_api_functions.sql

drop function if exists api.data_freshness();
drop function if exists api.mark_promise(text, text, text);
drop function if exists api.call_card(text);
drop function if exists api.recent_calls(text);
drop function if exists api.lead_activity(text, text);
drop function if exists api.open_lead(text);
drop function if exists api.home_counts();
drop function if exists api.search_leads(text, text);
drop function if exists api.list_leads(jsonb, text, text, integer);
drop function if exists private.activity_page(text, jsonb);
