-- Down for 20261202000300_core_functions.sql

drop policy if exists playbook_snippet_read on app.playbook_snippet;
drop policy if exists program_fact_read on app.program_fact;
drop policy if exists approach_stat_read on app.approach_stat;
drop policy if exists persona_stat_read on app.persona_stat;
drop policy if exists persona_read on app.persona;
drop function if exists app.can_read_reference();

drop function if exists private.hook_custom_access_token(jsonb);
drop function if exists private.hook_before_user_created(jsonb);
drop function if exists private.event_hd_claims(jsonb);
drop function if exists private.valid_lead_id(text);
drop function if exists private.filter_text(jsonb, text, integer);
drop function if exists private.filter_bigint(jsonb, text);
drop function if exists private.filter_boolean(jsonb, text);
drop function if exists private.filter_text_array(jsonb, text, integer);
drop function if exists private.decode_cursor(text, text);
drop function if exists private.encode_cursor(jsonb);
drop function if exists private.lead_state(boolean, text, text, integer, date, date, date, date, date);
drop function if exists private.promise_due(date, date);
drop function if exists private.add_working_days(date, integer);
drop function if exists private.today_ist();
drop function if exists private.now_ist();
drop function if exists private.log_access(private.access_ctx, text, text, jsonb, integer);
drop function if exists private.rate_check(private.access_ctx, text);
drop function if exists private.require_writable();
drop function if exists private.require_role(private.access_ctx, text[]);
drop function if exists private.in_scope(private.lead, private.access_ctx);
drop function if exists private.current_access();
drop function if exists private.resolve_role(text);
drop function if exists private.jwt_uid();

drop type if exists private.role_resolution;
drop type if exists private.access_ctx;
