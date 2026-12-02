-- Down for 20261204000800_nightly.sql: drops the four worker functions it added.

drop function if exists worker.export_access_log(bigint, integer);
drop function if exists worker.export_rows(text);
drop function if exists worker.lead_open_burst(integer);
drop function if exists worker.access_check();
