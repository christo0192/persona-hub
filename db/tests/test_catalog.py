"""Catalog checks: every api function obeys the rules of design 5.2, the private schema is
closed to the API roles, and the exposed schemas are api and app only."""

from __future__ import annotations

import re
import tomllib

import pytest

from helpers import ROOT

EXPECTED_API = {
    "list_leads", "search_leads", "home_counts", "open_lead", "lead_activity", "recent_calls",
    "call_card", "mark_promise", "data_freshness",
    "admin_list_leadership", "admin_add_leadership", "admin_remove_leadership",
    "admin_set_user_disabled", "admin_unmatched_owners", "admin_add_owner_alias", "admin_set_work_day",
    # 20261203000700_app_support
    "me", "lead_filter_options", "home_breakdown", "personas", "persona_page",
    "admin_list_program_facts", "admin_save_program_fact", "admin_set_program_fact_state",
    "admin_list_playbook_snippets", "admin_save_playbook_snippet", "admin_set_playbook_snippet_state",
    "admin_access_log", "admin_list_users", "admin_list_people", "admin_list_work_days", "admin_ops_status",
    "admin_resume_queue",
    # 20261213002000_lead_chat
    "chat_open", "chat_ask", "chat_poll", "chat_clear",
    # 20261216002300_call_list
    "call_list", "call_list_team", "lead_brief", "call_list_mark",
    # 20261215002200_pod_teams
    "admin_teams", "admin_decide_pod", "admin_set_team_source", "admin_apply_teams",
    # 20261219002600_exports
    "export_leads_start", "export_leads_page", "export_lead_start",
    # 20261225003200_lead_load
    "lead_load_status", "lead_load_ask", "lead_load_poll",
}

API_ROLES = ("anon", "authenticated", "service_role")


def api_functions(su):
    return su.execute(
        """select p.oid, p.proname, p.oid::regprocedure::text, p.prosecdef, p.proconfig,
                  pg_get_userbyid(p.proowner), p.prosrc, l.lanname, p.provolatile, p.proacl is null
           from pg_proc p
           join pg_namespace n on n.oid = p.pronamespace
           join pg_language l on l.oid = p.prolang
           where n.nspname = 'api'
           order by p.proname"""
    ).fetchall()


def test_api_function_set_is_exactly_the_built_list(su):
    assert {row[1] for row in api_functions(su)} == EXPECTED_API


@pytest.mark.parametrize("name", sorted(EXPECTED_API))
def test_api_function_rules(su, name):
    rows = [r for r in api_functions(su) if r[1] == name]
    assert len(rows) == 1, f"{name}: overloads are not allowed"
    oid, _, signature, secdef, config, owner, src, lang, volatility, acl_is_null = rows[0]

    assert secdef, f"{signature} must be security definer"
    assert config == ['search_path=""'], f"{signature} must set search_path = '' (got {config})"
    assert owner == "hub_api", f"{signature} must be owned by hub_api"
    assert lang == "plpgsql"
    assert volatility == "v", "api functions write the rate counter and the log, so they are volatile"

    # Grants: no default ACL (null means execute for public), nothing for public or anon.
    assert not acl_is_null, f"{signature} still has the default ACL (execute for public)"
    public_exec = su.execute(
        "select count(*) from aclexplode((select proacl from pg_proc where oid = %s)) a "
        "where a.grantee = 0 and a.privilege_type = 'EXECUTE'",
        [oid],
    ).fetchone()[0]
    assert public_exec == 0, f"{signature}: execute granted to public"
    for role, expected in (("anon", False), ("service_role", False), ("authenticated", True)):
        got = su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0]
        assert got is expected, f"{signature}: execute for {role} should be {expected}"

    body = src.lower()
    # No dynamic SQL.
    assert not re.search(r"\bexecute\b", body), f"{signature} contains EXECUTE"
    assert not re.search(r"\bformat\s*\(", body), f"{signature} contains format("
    # First statement is the access check, second the rate limit; the declare section does no work.
    match = re.match(r"\s*declare(?P<decl>.*?)\bbegin\b(?P<rest>.*)$", body, re.S)
    assert match, f"{signature}: expected DECLARE ... BEGIN"
    decl = match.group("decl")
    assert "private." not in decl.replace("private.access_ctx", "").replace("private.lead%rowtype", "").replace(
        "private.call%rowtype", ""
    ).replace("private.chat_request%rowtype", "").replace(
        "private.lead_load_request%rowtype", ""), f"{signature}: the declare section must not read anything"
    assert ":=" not in decl, f"{signature}: no initialisers in the declare section"
    assert re.match(
        r"\s*v\s*:=\s*private\.current_access\(\)\s*;\s*perform\s+private\.rate_check\(v,\s*'[a-z_]+'\)\s*;",
        match.group("rest"),
    ), f"{signature}: must start with current_access() then rate_check()"


LEAD_FUNCTIONS = {"list_leads", "search_leads", "home_counts", "open_lead", "lead_activity", "recent_calls",
                  "call_card", "mark_promise",
                  "me", "lead_filter_options", "home_breakdown", "personas", "persona_page",
                  "chat_open", "chat_ask", "chat_poll", "chat_clear",
                  "call_list", "call_list_team", "lead_brief", "call_list_mark",
                  "export_leads_start", "export_leads_page", "export_lead_start",
                  "lead_load_ask", "lead_load_poll"}


@pytest.mark.parametrize("name", sorted(LEAD_FUNCTIONS))
def test_lead_functions_filter_through_in_scope(su, name):
    src = next(r[6] for r in api_functions(su) if r[1] == name).lower()
    if name in ("export_leads_start", "export_leads_page"):
        # their leads come only from the row source, whose every row passes private.in_scope
        assert "private.export_lead_rows(" in src and "from private.lead " not in src
        src = su.execute("select prosrc from pg_proc where proname = 'export_lead_rows'").fetchone()[0].lower()
    if name == "lead_load_poll":
        # its answer, ready included, comes only from the answer helper, which judges the stored lead
        assert "private.lead_load_answer(" in src
        src = su.execute("select prosrc from pg_proc where proname = 'lead_load_answer'").fetchone()[0].lower()
    assert "private.in_scope(" in src


def test_private_schema_is_closed(su):
    for role in API_ROLES:
        usage = su.execute("select has_schema_privilege(%s, 'private', 'usage')", [role]).fetchone()[0]
        assert usage is False, f"{role} has usage on schema private"
    assert su.execute("select has_schema_privilege('authenticated', 'api', 'usage')").fetchone()[0]
    assert su.execute("select has_schema_privilege('authenticated', 'app', 'usage')").fetchone()[0]
    assert not su.execute("select has_schema_privilege('anon', 'api', 'usage')").fetchone()[0]
    assert not su.execute("select has_schema_privilege('anon', 'app', 'usage')").fetchone()[0]
    for schema in ("private", "api", "app"):
        owner = su.execute(
            "select pg_get_userbyid(nspowner) from pg_namespace where nspname = %s", [schema]
        ).fetchone()[0]
        assert owner == "hub_api"


def private_tables(su):
    return [
        r[0]
        for r in su.execute(
            "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'private' and c.relkind in ('r', 'p') order by 1"
        ).fetchall()
    ]


def test_every_private_table_has_rls_no_policies_no_grants(su):
    tables = private_tables(su)
    assert len(tables) >= 27
    for table in tables:
        rls, owner = su.execute(
            "select c.relrowsecurity, pg_get_userbyid(c.relowner) from pg_class c "
            "join pg_namespace n on n.oid = c.relnamespace where n.nspname = 'private' and c.relname = %s",
            [table],
        ).fetchone()
        assert rls, f"private.{table}: RLS not enabled"
        assert owner == "hub_api", f"private.{table}: owner {owner}"
        policies = su.execute(
            "select count(*) from pg_policies where schemaname = 'private' and tablename = %s", [table]
        ).fetchone()[0]
        assert policies == 0, f"private.{table} has policies"
        for role in API_ROLES:
            for privilege in ("select", "insert", "update", "delete", "truncate", "references", "trigger"):
                got = su.execute(
                    "select has_table_privilege(%s, %s, %s)", [role, f"private.{table}", privilege]
                ).fetchone()[0]
                assert got is False, f"{role} has {privilege} on private.{table}"


def test_hub_api_is_not_powerful(su):
    row = su.execute(
        "select rolsuper, rolcanlogin, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication "
        "from pg_roles where rolname = 'hub_api'"
    ).fetchone()
    assert row == (False, False, False, False, False, False)


def test_private_functions_are_not_executable_by_api_roles(su):
    rows = su.execute(
        """select p.oid, p.oid::regprocedure::text, pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig
           from pg_proc p join pg_namespace n on n.oid = p.pronamespace
           where n.nspname = 'private'"""
    ).fetchall()
    assert rows
    hooks = {"private.hook_before_user_created(jsonb)", "private.hook_custom_access_token(jsonb)"}
    for oid, signature, owner, secdef, config in rows:
        assert owner == "hub_api", signature
        if secdef:
            assert config == ['search_path=""'], f"{signature}: definer without search_path"
        for role in API_ROLES:
            got = su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0]
            assert got is False, f"{role} can execute {signature}"
        auth_admin = su.execute(
            "select has_function_privilege('supabase_auth_admin', %s, 'execute')", [oid]
        ).fetchone()[0]
        assert auth_admin is (signature in hooks), signature


# 20261218002500_formatted_date_filter: the formatted-date helpers. A helper that raises is stable,
# never immutable; only the pure window arithmetic is immutable.
FORMATTED_DATE_HELPERS = {
    "private.iso_date_filter(text,text)": "s",
    "private.entry_filter(jsonb)": "s",
    "private.entry_window(text,date,date,date)": "i",
    "private.cursor_month_base(jsonb,date)": "s",
}


def test_formatted_date_helpers_are_declared_as_designed(su):
    rows = su.execute(
        """select p.oid::regprocedure::text, p.provolatile, p.prosecdef, p.proconfig, pg_get_userbyid(p.proowner)
           from pg_proc p join pg_namespace n on n.oid = p.pronamespace
           where n.nspname = 'private'
             and p.proname in ('iso_date_filter', 'entry_filter', 'entry_window', 'cursor_month_base')"""
    ).fetchall()
    got = {sig.replace(", ", ","): (vol, secdef, config, owner) for sig, vol, secdef, config, owner in rows}
    assert {k: v[0] for k, v in got.items()} == FORMATTED_DATE_HELPERS
    for signature, (_vol, secdef, config, owner) in got.items():
        assert secdef is False and config == ['search_path=""'] and owner == "hub_api", signature


# 20261219002600_exports: the export helpers. The filter check and the role switch raise, so they are
# stable; the settle step writes (closing rows, prune), volatile; the row source is plain SQL without
# settings (so the planner inlines it), stable.
EXPORT_HELPERS = {
    "private.lead_list_filters(jsonb)": ("s", "plpgsql", ['search_path=""']),
    "private.export_allowed(private.access_ctx)": ("s", "plpgsql", ['search_path=""']),
    "private.export_settle(timestamp with time zone)": ("v", "plpgsql", ['search_path=""']),
    "private.export_lead_rows(private.access_ctx,text[],text[],text[],text,text[],boolean,boolean,bigint,text,"
    "date,date,boolean,date,text,text,text)": ("s", "sql", None),
}


def test_export_helpers_are_declared_as_designed(su):
    rows = su.execute(
        """select p.oid::regprocedure::text, p.provolatile, l.lanname, p.proconfig, p.prosecdef,
                  pg_get_userbyid(p.proowner)
           from pg_proc p join pg_namespace n on n.oid = p.pronamespace join pg_language l on l.oid = p.prolang
           where n.nspname = 'private' and p.proname in ('lead_list_filters', 'export_allowed', 'export_settle',
                                                                 'export_lead_rows')"""
    ).fetchall()
    got = {sig.replace(", ", ","): (vol, lang, config) for sig, vol, lang, config, _sd, _o in rows}
    assert got == EXPORT_HELPERS
    assert all(secdef is False and owner == "hub_api" for *_x, secdef, owner in rows)


def _plain(src: str) -> str:
    """SQL text without comments, whitespace and the v_ / p_ prefixes of variables and parameters."""
    src = re.sub(r"--[^\n]*", "", src)
    src = re.sub(r"\b[vp]_(?=[a-z])", "", src)
    return re.sub(r"\s+", "", src)


def _between(src: str, first: str, last: str) -> str:
    return src[src.index(first):src.index(last) + len(last)]


def test_export_filter_check_and_predicate_match_list_leads(su):
    """The export repeats list_leads' filter check and its filter predicate. Both must stay the same
    text in both (apart from variable names, comments and layout), so a change to one, a key, an
    error detail or a comparison, fails here until the other has it too."""
    def src(signature: str) -> str:
        return su.execute("select prosrc from pg_proc where oid = %s::regprocedure", [signature]).fetchone()[0]

    listed = src("api.list_leads(jsonb,text,text,integer)")
    helper = src("private.lead_list_filters(jsonb)")
    rows = src("private.export_lead_rows(private.access_ctx,text[],text[],text[],text,text[],boolean,boolean,bigint,"
               "text,date,date,boolean,date,text,text,text)")
    end_check = "from private.entry_filter(v_filters) as f;"
    check = _between(listed, "v_filters := coalesce(p_filters", end_check)
    check = check.replace("into v_em, v_from, v_to", "into entry_month, entry_from, entry_to")
    assert _plain(check) == _plain(_between(helper, "v_filters := coalesce(p_filters", end_check))

    where = _between(listed, "where private.in_scope(l, v)", "(v_hi is null or l.entry_date < v_hi)")
    mine = _between(rows, "where private.in_scope(l, v)", "(p_hi is null or l.entry_date < p_hi)")
    mine = re.sub(r"and \(p_after is null or l\.lead_id > p_after\)\s*and \(p_upto is null or l\.lead_id <= p_upto\)",
                  "", mine)
    assert "p_after" not in mine and _plain(where) == _plain(mine)


def test_export_rows_are_inlined_into_the_callers(su):
    """The planner inlines the row source: the plan reads private.lead directly, no function scan."""
    with su.transaction(force_rollback=True):
        su.execute("set local role hub_api")
        plan = "\n".join(r[0] for r in su.execute(
            """explain select count(*) from private.export_lead_rows(
                 row(null, null, null, 'leadership', null)::private.access_ctx, null, null, null, null, null,
                 null, null, null, null, null, null, false, date '2026-12-02', 'priority', null, null)""").fetchall())
    assert "Function Scan" not in plan and " on lead " in plan, plan


WORKER_FUNCTIONS = {
    # 20261202000600: the retention prune; 20261205001100: the access-log days as its one argument
    # (the zero-argument function is gone, not kept beside it)
    "worker.prune_retention(integer)": 1,
    # 20261204000800: the nightly access check, the lead-open alert reading, the export rows
    "worker.access_check()": 0,
    "worker.lead_open_burst(integer)": 1,
    "worker.export_rows(text)": 1,
    "worker.export_access_log(bigint,integer)": 2,
    # 20261211001800: the nightly prune of the seen-transcript record (keep days, 30 to 500)
    "worker.prune_seen(integer)": 1,
    # 20261212001900: the nightly retention of the packed dials (keep days, 30 to 730)
    "worker.prune_dials(integer)": 1,
    # 20261213002000: lead chat (claim, mask, context, group figures, heartbeat, finish, reclaim, retention)
    "worker.chat_claim(text,integer,integer)": 3,
    "worker.chat_set_question(bigint,text,text)": 3,
    "worker.chat_context(bigint,text,jsonb)": 3,
    "worker.chat_group(bigint,text,jsonb)": 3,
    "worker.chat_heartbeat(bigint,text,integer,text,jsonb)": 5,
    "worker.chat_finish(bigint,text,text,jsonb,text,jsonb)": 6,
    "worker.chat_reclaim()": 0,
    "worker.prune_chat(integer)": 1,
    # 20261214002100: the chat transcript store (plan, fill, read, hand-off, retention, figures)
    "worker.chat_tx_plan(bigint,text,jsonb)": 3,
    "worker.chat_tx_put(bigint,text,uuid,jsonb)": 4,
    "worker.chat_tx_fill_done(bigint,text,uuid,jsonb)": 4,
    "worker.chat_transcript(bigint,text,jsonb)": 3,
    "worker.chat_tx_handoff_want(jsonb)": 1,
    "worker.chat_tx_handoff_put(jsonb)": 1,
    "worker.prune_chat_tx(text)": 1,
    "worker.chat_tx_stats()": 0,
    # 20261216002300: the nightly retention of the call list's "Called" ticks
    "worker.prune_call_list()": 0,
    # 20261215002200: the teams lock (the facts run's first statement) and the people's teams
    "worker.lock_teams()": 0,
    "worker.apply_person_teams()": 0,
    # 20261222002900: keeping only working leads (candidates, dry-run counts, batch delete, India ids,
    # the removal records the facts sync reads and clears)
    "worker.retention_candidates(boolean,integer,jsonb)": 3,
    "worker.retention_preview(text[],jsonb)": 2,
    "worker.retire_leads(text[],jsonb)": 2,
    "worker.prune_india_ids()": 0,
    "worker.retired_among(text[])": 1,
    "worker.clear_retired(text[])": 1,
    # 20261223003000: the nightly mirror of finished analysis to the warehouse archive (changed leads,
    # their documents, the full check's slices, the marks of what the warehouse accepted)
    "worker.archive_changed(timestamp with time zone,text,integer)": 3,
    "worker.archive_docs(text[])": 1,
    "worker.archive_sweep(integer,integer,text,integer)": 4,
    "worker.mark_archived(jsonb)": 1,
    # 20261224003100: removing analysed leads after a proof and restoring them (the check, the
    # delete, the restore's marking, list, hold, record, put-back, result and expiry, the removed
    # leads' share of the nightly figures, the counts)
    "worker.retire_check(text[])": 1,
    "worker.retire_analysed(text[],jsonb,jsonb)": 3,
    "worker.restore_mark_pending(text[])": 1,
    "worker.restore_pending_list(integer)": 1,
    "worker.restore_record(text)": 1,
    "worker.restore_pending_among(text[])": 1,
    "worker.restore_lead_analysis(text,text)": 2,
    "worker.restore_result(text,text,text)": 3,
    "worker.restore_expire(integer)": 1,
    "worker.restore_drop(text,boolean)": 2,
    "worker.retired_persona_counts()": 0,
    "worker.retired_units(date)": 1,
    "worker.retired_counts(boolean)": 1,
    # 20261225003200: loading a removed lead again (claim, scope, keep reason, finish, fail, reclaim,
    # counts, retention)
    "worker.lead_load_claim(text,integer,integer,integer)": 4,
    "worker.lead_load_scope(text,text,bigint,bigint)": 4,
    "worker.lead_load_extend(text,text,integer)": 3,
    "worker.lead_load_decline(text,text,text)": 3,
    "worker.lead_load_mark_loaded(text,text)": 2,
    "worker.lead_load_finish(text,text,text,text)": 4,
    "worker.lead_load_fail(text,text,text,boolean,boolean)": 5,
    "worker.lead_load_reclaim(integer)": 1,
    "worker.lead_load_counts()": 0,
    "worker.prune_lead_load(integer)": 1,
}


def test_worker_schema_functions_are_narrow(su):
    """The worker schema holds only the worker's own narrow functions. Each runs as hub_api with
    an empty search path, has no dynamic SQL, and only hub_worker may execute it (never public,
    anon, authenticated or service_role)."""
    rows = su.execute(
        """select p.oid, p.oid::regprocedure::text, pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig,
                  p.pronargs, p.prosrc
           from pg_proc p join pg_namespace n on n.oid = p.pronamespace
           where n.nspname = 'worker'"""
    ).fetchall()
    assert {r[1]: r[5] for r in rows} == WORKER_FUNCTIONS
    for oid, signature, owner, secdef, config, _nargs, src in rows:
        assert owner == "hub_api" and secdef and config == ['search_path=""'], signature
        body = src.lower()
        assert not re.search(r"\bexecute\b", body) and not re.search(r"\bformat\s*\(", body), signature
        public = su.execute(
            "select count(*) from aclexplode((select proacl from pg_proc where oid = %s)) a where a.grantee = 0",
            [oid],
        ).fetchone()[0]
        assert public == 0, f"{signature}: granted to public"
        for role in API_ROLES:
            assert not su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0]
        assert su.execute("select has_function_privilege('hub_worker', %s, 'execute')", [oid]).fetchone()[0]
    for schema in ("api", "private", "app"):
        granted = su.execute(
            """select count(*) from pg_proc p join pg_namespace n on n.oid = p.pronamespace
               where n.nspname = %s and has_function_privilege('hub_worker', p.oid, 'execute')""",
            [schema],
        ).fetchone()[0]
        assert granted == 0, f"hub_worker can execute a function in schema {schema}"


def test_app_reference_tables(su):
    tables = [
        r[0]
        for r in su.execute(
            "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'app' and c.relkind = 'r' order by 1"
        ).fetchall()
    ]
    assert set(tables) == {"persona", "persona_stat", "approach_stat", "program_fact", "playbook_snippet",
                           "taxonomy_label"}
    for table in tables:
        rls = su.execute(
            "select relrowsecurity from pg_class where oid = %s::regclass", [f"app.{table}"]
        ).fetchone()[0]
        assert rls
        policies = su.execute(
            "select roles::text[], cmd, qual from pg_policies where schemaname = 'app' and tablename = %s", [table]
        ).fetchall()
        assert len(policies) == 1
        roles, cmd, qual = policies[0]
        assert roles == ["authenticated"] and cmd == "SELECT"
        assert "can_read_reference" in qual
        assert su.execute("select has_table_privilege('authenticated', %s, 'select')", [f"app.{table}"]).fetchone()[0]
        for privilege in ("insert", "update", "delete", "truncate"):
            assert not su.execute(
                "select has_table_privilege('authenticated', %s, %s)", [f"app.{table}", privilege]
            ).fetchone()[0]
        for role in ("anon", "service_role"):
            assert not su.execute(
                "select has_table_privilege(%s, %s, 'select')", [role, f"app.{table}"]
            ).fetchone()[0]


def test_new_functions_start_without_execute(su):
    """Default privileges: a function hub_api creates later starts with no grants at all."""
    with su.transaction(force_rollback=True):
        su.execute("set local role hub_api")
        su.execute("create function api.tmp_probe() returns int language sql as 'select 1'")
        su.execute("reset role")
        for role in ("anon", "authenticated", "service_role"):
            got = su.execute("select has_function_privilege(%s, 'api.tmp_probe()', 'execute')", [role]).fetchone()[0]
            assert got is False, role


def test_config_exposes_only_api_and_app():
    config = tomllib.loads((ROOT / "supabase" / "config.toml").read_text(encoding="utf-8"))
    assert config["api"]["schemas"] == ["api", "app"]
    assert "public" not in config["api"].get("extra_search_path", [])


def test_migration_files_named_for_the_cli():
    names = sorted(p.name for p in (ROOT / "supabase" / "migrations").glob("*.sql"))
    downs = sorted(p.name for p in (ROOT / "supabase" / "migrations_down").glob("*.sql"))
    assert names and names == downs
    for name in names:
        assert re.match(r"^\d{14}_[a-z0-9_]+\.sql$", name), name
