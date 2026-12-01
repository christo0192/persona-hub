-- Down for 20261202000500_admin_functions.sql

drop function if exists api.admin_set_work_day(date, boolean, text);
drop function if exists api.admin_add_owner_alias(text, bigint);
drop function if exists api.admin_unmatched_owners();
drop function if exists api.admin_set_user_disabled(text, boolean);
drop function if exists api.admin_remove_leadership(text);
drop function if exists api.admin_add_leadership(text, text);
drop function if exists api.admin_list_leadership();
