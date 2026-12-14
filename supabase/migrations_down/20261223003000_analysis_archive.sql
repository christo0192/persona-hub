-- Down for 20261223003000_analysis_archive: drops the four worker functions, the document builder, the digest and time helpers and
-- the marks (private.lead_archive_mark). The warehouse table keeps what it holds; with the marks
-- gone the next mirror after an up migration sends every analysed lead again (the warehouse's
-- latest view picks one row per lead). Switch HUB_ARCHIVE_MODE to off first: a worker with it on
-- calls these functions.

set role hub_api;

drop function worker.mark_archived(jsonb);
drop function worker.archive_sweep(integer, integer, text, integer);
drop function worker.archive_docs(text[]);
drop function worker.archive_changed(timestamptz, text, integer);

drop function private.archive_db_digest(text);
drop function private.archive_doc(text);
drop function private.archive_time(timestamptz);

drop table private.lead_archive_mark;

reset role;
