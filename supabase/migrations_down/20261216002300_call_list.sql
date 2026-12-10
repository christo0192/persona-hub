-- Down for 20261216002300_call_list: drops the four api functions, worker.prune_call_list, the
-- private helpers, the trigger on private.call_analysis and its function, the tables
-- private.call_list_done and private.lead_signal with their rows (the ticks and the copied call
-- facts; the call analyses they came from stay), and the flag brief_peer_replies. The access log rows
-- written by these functions stay (their action values existed before).

set role hub_api;

drop function api.call_list_mark(text, boolean);
drop function api.lead_brief(text);
drop function api.call_list_team(text);
drop function api.call_list(bigint, boolean);
drop function worker.prune_call_list();

drop function private.lead_brief_body(text, date);
drop function private.brief_counts(text[], text);
drop function private.brief_peer_reply(text, text, text[]);
drop function private.brief_group(text, integer);
drop function private.brief_raised(text[], text);
drop function private.call_list_called(private.access_ctx, date, bigint[], text);
drop function private.call_list_rows(private.access_ctx, date, bigint[], text);
drop function private.log_list_once(private.access_ctx, jsonb, integer);

drop trigger call_analysis_lead_signal on private.call_analysis;
drop function private.lead_signal_from_analysis();

drop function private.next_facts_refresh();
drop function private.brief_summary_ok(text);
drop function private.cut_at_word(text, integer);
drop function private.json_date(jsonb);

drop index private.lead_enrolled_idx;
drop table private.call_list_done;
drop table private.lead_signal;

delete from private.app_flag where name = 'brief_peer_replies';

reset role;
