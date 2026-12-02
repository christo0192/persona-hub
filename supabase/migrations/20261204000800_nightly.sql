-- The nightly housekeeping's database side (design 5.4, 7, 9, 10.2): four functions in schema
-- worker, each security definer as hub_api with search_path '', each executable by hub_worker
-- only (never by public, anon, authenticated or service_role), none with dynamic SQL.
--
--   worker.access_check()               the nightly production access check (design 10.2)
--   worker.lead_open_burst(integer)     the lead-open alert (design 9, 10.1): counts only
--   worker.export_rows(text)            rows of six app-owned tables for the nightly export (5.4)
--   worker.export_access_log(bigint, integer)
--                                       the audit log for the export, in id order after a bound
--
-- No table or column changes: private.objection_exchange already has approach_code (with the
-- same check as the other codes), and the statistics tables, call_analysis.checks and the
-- sync bookkeeping are already reachable through the worker's views.

set role hub_api;

-- ---------------------------------------------------------------------------
-- worker.access_check(): what the access rules should give each user, against what the API's
-- own predicate gives (design 10.2)
-- ---------------------------------------------------------------------------
-- For every row of private.app_user it counts the leads the user should see, twice:
--   expected: the access rules written out again here from the design, not through
--             private.resolve_role or private.in_scope: nobody outside the allowed email
--             domain, nobody disabled by an admin or marked inactive in HR; then the fixed admin
--             list and the leadership allowlist see every lead; then an active HR person sees the
--             leads they own and the leads owned by their direct reports (people whose HR
--             manager_email is theirs); removed leads are seen by nobody;
--   api:      what list_leads counts with no filter: private.current_access() for that user
--             (0 when it refuses), then private.in_scope over every lead.
-- The design's wording (the worker sets the user id in the request claims and calls list_leads
-- in a read-only transaction) cannot work: list_leads writes the access log and the rate
-- counter, and the worker cannot execute api functions. So the claims are set here, inside one
-- function, only around the call to private.current_access(), and put back as they were before
-- the function returns; nothing is logged and no rate counter moves, and the worker gains no
-- way to act as a user for anything else.
--
-- Returns {"users_checked": n, "differences": [{"user_key", "expected", "api"}]}: one entry per
-- user whose two counts differ, none when all match. user_key is the first 16 hex characters of
-- sha256(user_id): opaque to the worker (it cannot read app_user), matchable by an operator with
-- database access. Counts only: no lead id, email, name or role leaves the function.
-- Execute: hub_worker only.
create function worker.access_check()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_claims   text;
  v_sub      text;
  v_domain   text;
  v_user     record;
  v_ctx      private.access_ctx;
  v_person   private.person%rowtype;
  v_has_hr   boolean;
  v_expected bigint;
  v_api      bigint;
  v_checked  integer;
  v_diffs    jsonb;
begin
  v_claims := current_setting('request.jwt.claims', true);
  v_sub := current_setting('request.jwt.claim.sub', true);
  v_checked := 0;
  v_diffs := '[]'::jsonb;

  select f.value #>> '{}' into v_domain
  from private.app_flag f
  where f.name = 'allowed_email_domain' and jsonb_typeof(f.value) = 'string';

  for v_user in
    select u.user_id, u.email, u.disabled_by_admin from private.app_user u order by u.user_id
  loop
    v_checked := v_checked + 1;

    -- expected, from the rules
    select * into v_person from private.person p where p.email = v_user.email;
    v_has_hr := found;
    if v_user.disabled_by_admin
       or v_domain is null or v_domain = ''
       or split_part(v_user.email, '@', 2) <> lower(v_domain)
       or (v_has_hr and not v_person.is_active) then
      v_expected := 0;
    elsif exists (select 1 from private.admin_email a where a.email = v_user.email)
       or exists (select 1 from private.leadership_allowlist a where a.email = v_user.email) then
      select count(*) into v_expected from private.lead l where l.removed_at is null;
    elsif v_has_hr then
      select count(*) into v_expected
      from private.lead l
      where l.removed_at is null
        and (l.owner_person_id = v_person.person_id
             or l.owner_person_id in (
               select r.person_id from private.person r where r.manager_email = v_person.email));
    else
      v_expected := 0;
    end if;

    -- api, through the API's own identity check and scope predicate
    v_api := 0;
    begin
      perform pg_catalog.set_config('request.jwt.claim.sub', '', true);
      perform pg_catalog.set_config('request.jwt.claims',
        jsonb_build_object('sub', v_user.user_id::text, 'role', 'authenticated')::text, true);
      v_ctx := private.current_access();
      select count(*) into v_api from private.lead l where private.in_scope(l, v_ctx);
    exception when sqlstate '42501' then
      v_api := 0;  -- refused: no role, disabled, inactive, outside the domain
    end;

    if v_expected <> v_api then
      v_diffs := v_diffs || jsonb_build_array(jsonb_build_object(
        'user_key', left(encode(pg_catalog.sha256(convert_to(v_user.user_id::text, 'UTF8')), 'hex'), 16),
        'expected', v_expected,
        'api', v_api));
    end if;
  end loop;

  -- put the request claims back as they were
  perform pg_catalog.set_config('request.jwt.claims', coalesce(v_claims, ''), true);
  perform pg_catalog.set_config('request.jwt.claim.sub', coalesce(v_sub, ''), true);

  return jsonb_build_object('users_checked', v_checked, 'differences', v_diffs);
end
$$;

comment on function worker.access_check() is
  'Nightly access check (design 10.2): per user, leads the rules give against leads the API gives. '
  'Returns counts and opaque user keys of differences only. Execute: hub_worker only.';

-- ---------------------------------------------------------------------------
-- worker.lead_open_burst(p_more_than): a burst of lead opens (design 9, 10.1)
-- ---------------------------------------------------------------------------
-- Counts open_lead rows of private.access_log in the last 60 minutes per user and returns
-- {"users_over": how many users opened more than p_more_than leads, "max_opens": the highest
-- count of any one user}. Never who, never which leads. p_more_than is 1 to 100000.
-- Execute: hub_worker only.
create function worker.lead_open_burst(p_more_than integer)
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v_users bigint;
  v_max   bigint;
begin
  if p_more_than is null or p_more_than < 1 or p_more_than > 100000 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_more_than';
  end if;
  select coalesce(count(*) filter (where c.n > p_more_than), 0), coalesce(max(c.n), 0)
    into v_users, v_max
  from (
    select a.user_id, count(*) as n
    from private.access_log a
    where a.action = 'open_lead' and a.at > now() - interval '60 minutes'
    group by a.user_id
  ) as c;
  return jsonb_build_object('users_over', v_users, 'max_opens', v_max);
end
$$;

comment on function worker.lead_open_burst(integer) is
  'Lead-open alert (design 10.1): how many users opened more than p_more_than leads in the last hour, '
  'and the highest count. Counts only. Execute: hub_worker only.';

-- ---------------------------------------------------------------------------
-- worker.export_rows(p_table): the app-owned tables for the nightly export (design 5.4)
-- ---------------------------------------------------------------------------
-- One JSON object per row of one of the tables design 5.4 lists (all but the access log, which
-- worker.export_access_log sends in increments), with a fixed column list per table (the
-- worker's export module holds the matching BigQuery schema). p_table is one of
-- leadership_allowlist, owner_alias (manual rows only), promise_mark, program_fact,
-- playbook_snippet, erasure_suppression; anything else is invalid_argument. The jsonb column
-- program_fact.value is returned as JSON text.
-- Personal data in these rows: emails (leadership_allowlist.email and added_by; approved_by,
-- requested_by where an email was recorded), user ids (promise_mark.marked_by), people's names
-- (owner_alias.alias) and lead ids (promise_mark, erasure_suppression).
-- This gives hub_worker read access to these tables, for the export only.
-- Execute: hub_worker only.
create function worker.export_rows(p_table text)
returns setof jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
begin
  if p_table = 'leadership_allowlist' then
    return query
      select jsonb_build_object('email', t.email, 'added_by', t.added_by, 'added_at', t.added_at, 'note', t.note)
      from private.leadership_allowlist t order by t.email;
  elsif p_table = 'owner_alias' then
    return query
      select jsonb_build_object('alias', t.alias, 'person_id', t.person_id, 'source', t.source,
                                'updated_at', t.updated_at)
      from private.owner_alias t where t.source = 'manual' order by t.alias;
  elsif p_table = 'promise_mark' then
    return query
      select jsonb_build_object('lead_id', t.lead_id, 'promise_key', t.promise_key, 'marked_by', t.marked_by,
                                'marked_at', t.marked_at, 'mark', t.mark)
      from private.promise_mark t order by t.lead_id, t.promise_key;
  elsif p_table = 'program_fact' then
    return query
      select jsonb_build_object('fact_id', t.fact_id, 'topic', t.topic, 'text', t.text,
                                'value', case when t.value is null then null else t.value::text end,
                                'valid_from', t.valid_from, 'valid_to', t.valid_to,
                                'approved_by', t.approved_by, 'approved_at', t.approved_at, 'version', t.version)
      from app.program_fact t order by t.fact_id;
  elsif p_table = 'playbook_snippet' then
    return query
      select jsonb_build_object('snippet_id', t.snippet_id, 'pid', t.pid, 'trigger_kind', t.trigger_kind,
                                'trigger_code', t.trigger_code, 'text', t.text, 'fact_ids', to_jsonb(t.fact_ids),
                                'evidence_exchange_ids', to_jsonb(t.evidence_exchange_ids),
                                'evidence_n', t.evidence_n, 'evidence_enrolled', t.evidence_enrolled,
                                'approved_by', t.approved_by, 'approved_at', t.approved_at,
                                'version', t.version, 'active', t.active)
      from app.playbook_snippet t order by t.snippet_id;
  elsif p_table = 'erasure_suppression' then
    return query
      select jsonb_build_object('lead_id', t.lead_id, 'requested_at', t.requested_at,
                                'requested_by', t.requested_by)
      from private.erasure_suppression t order by t.lead_id;
  else
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_table';
  end if;
end
$$;

comment on function worker.export_rows(text) is
  'Rows of one app-owned table for the nightly export (design 5.4), fixed columns per table. '
  'Execute: hub_worker only.';

-- ---------------------------------------------------------------------------
-- worker.export_access_log(p_after_id, p_limit): the audit log for the export (design 5.4, 9)
-- ---------------------------------------------------------------------------
-- The audit log is kept 90 days here and longer in BigQuery, so it is exported append-only: at
-- most p_limit rows (1 to 100000) with an id above p_after_id (0 or more), in id order, one JSON
-- object per row (filters as JSON text). The worker keeps the last id it sent and asks again
-- until a batch comes back short. Rows pruned before they were sent leave a gap in the ids, not
-- an error. Personal data: user ids, lead ids and the filters of logged calls.
-- Execute: hub_worker only.
create function worker.export_access_log(p_after_id bigint, p_limit integer)
returns setof jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
begin
  if p_after_id is null or p_after_id < 0 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_after_id';
  end if;
  if p_limit is null or p_limit < 1 or p_limit > 100000 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'p_limit';
  end if;
  return query
    select jsonb_build_object('id', t.id, 'user_id', t.user_id, 'app_role', t.app_role, 'action', t.action,
                              'lead_id', t.lead_id,
                              'filters', case when t.filters is null then null else t.filters::text end,
                              'rows_returned', t.rows_returned, 'at', t.at)
    from private.access_log t
    where t.id > p_after_id
    order by t.id
    limit p_limit;
end
$$;

comment on function worker.export_access_log(bigint, integer) is
  'The access log for the nightly export, append-only: up to p_limit rows with an id above p_after_id, '
  'in id order. Execute: hub_worker only.';

-- ---------------------------------------------------------------------------
-- Grants: hub_worker only
-- ---------------------------------------------------------------------------

revoke all on function worker.access_check() from public, anon, authenticated, service_role;
revoke all on function worker.lead_open_burst(integer) from public, anon, authenticated, service_role;
revoke all on function worker.export_rows(text) from public, anon, authenticated, service_role;
revoke all on function worker.export_access_log(bigint, integer) from public, anon, authenticated, service_role;
grant execute on function worker.access_check() to hub_worker;
grant execute on function worker.lead_open_burst(integer) to hub_worker;
grant execute on function worker.export_rows(text) to hub_worker;
grant execute on function worker.export_access_log(bigint, integer) to hub_worker;

reset role;
