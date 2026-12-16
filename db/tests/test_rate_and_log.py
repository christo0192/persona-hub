"""Rate limits trip and raise rate_limited before any work; access_log rows are written
where design 5.2 says (and only there)."""

from __future__ import annotations

import uuid

import pytest
from test_role_matrix import ALL_FUNCTIONS, args_for

from helpers import expect_error

NEW_ADMIN = [
    "admin_list_program_facts", "admin_save_program_fact", "admin_set_program_fact_state",
    "admin_list_playbook_snippets", "admin_save_playbook_snippet", "admin_set_playbook_snippet_state",
    "admin_access_log", "admin_list_users", "admin_list_people", "admin_list_work_days", "admin_ops_status",
    "admin_resume_queue",
    # 20261215002200_pod_teams
    "admin_teams", "admin_decide_pod", "admin_set_team_source", "admin_apply_teams",
]
ACTION = {
    "list_leads": "list", "search_leads": "search", "home_counts": "home", "open_lead": "open",
    "lead_activity": "open", "call_card": "open", "recent_calls": "calls", "mark_promise": "mark",
    "data_freshness": "fresh",
    "admin_list_leadership": "admin", "admin_add_leadership": "admin", "admin_remove_leadership": "admin",
    "admin_set_user_disabled": "admin", "admin_unmatched_owners": "admin", "admin_add_owner_alias": "admin",
    "admin_set_work_day": "admin",
    "me": "me", "lead_filter_options": "options", "home_breakdown": "home", "personas": "persona",
    "persona_page": "persona",
    **{fn: "admin" for fn in NEW_ADMIN},
    # 20261216002300_call_list
    "call_list": "list", "call_list_team": "list", "lead_brief": "open", "call_list_mark": "mark",
    # 20261219002600_exports: starts of both kinds share export; a page counts as a list page
    "export_leads_start": "export", "export_lead_start": "export", "export_leads_page": "list",
}
LIMITS = {"list": 600, "search": 300, "home": 600, "open": 300, "calls": 600, "mark": 300, "fresh": 600,
          "admin": 300, "me": 600, "options": 600, "persona": 600,
          # 20261213002000_lead_chat
          "chat": 10, "chat_poll": 1200, "chat_read": 300,
          # 20261219002600_exports
          "export": 20,
          # 20261225003200_lead_load
          "lead_load": 10, "lead_load_poll": 1200}
LOGGED = {
    "list_leads": "list", "search_leads": "search", "open_lead": "open_lead", "lead_activity": "lead_activity",
    "call_card": "call_card", "mark_promise": "mark_promise",
    "admin_list_leadership": "admin", "admin_add_leadership": "admin", "admin_remove_leadership": "admin",
    "admin_set_user_disabled": "admin", "admin_unmatched_owners": "admin", "admin_add_owner_alias": "admin",
    "admin_set_work_day": "admin",
    **{fn: "admin" for fn in NEW_ADMIN},
    # 20261216002300_call_list: the brief is a lead read; the lists and the tick are list rows
    "call_list": "list", "call_list_team": "list", "lead_brief": "open_lead", "call_list_mark": "list",
    # 20261219002600_exports: one export row per start, none per page
    "export_leads_start": "export", "export_lead_start": "export",
}


def caller_for(fn: str) -> str:
    if fn.startswith("admin_"):
        return "admin"
    return "pa_a1"


def test_configured_limits_match_the_design(su):
    rows = dict(su.execute("select action, per_hour from private.rate_limit").fetchall())
    assert rows == LIMITS


def prefill(su, user_id, action: str, n: int, minutes_ago: int = 0):
    su.execute(
        "insert into private.rate_counter (user_id, action, minute, n) "
        "values (%s, %s, date_trunc('minute', now()) - make_interval(mins => %s), %s) "
        "on conflict (user_id, action, minute) do update set n = excluded.n",
        [user_id, action, minutes_ago, n],
    )


@pytest.mark.parametrize("fn", ALL_FUNCTIONS)
def test_every_function_is_rate_limited_before_work(su, as_user, world, fn):
    key = caller_for(fn)
    action = ACTION[fn]
    prefill(su, world.users[key].user_id, action, LIMITS[action])
    api = as_user(key)
    expect_error("rate_limited", api.call, fn, rollback=True, **args_for(world, fn, key))
    # The limit is checked before arguments are even looked at.
    if fn in ("open_lead", "lead_activity"):
        expect_error("rate_limited", api.call, fn, rollback=True, p_lead_id="bad id!")
    if fn == "search_leads":
        expect_error("rate_limited", api.call, fn, rollback=True, p_q="")


def test_limit_trips_at_exactly_the_limit(su, as_user, world):
    user = world.users["pa_a1"]
    prefill(su, user.user_id, "home", LIMITS["home"] - 2, minutes_ago=30)
    api = as_user("pa_a1")
    api.call("home_counts")  # 599
    api.call("home_counts")  # 600: still allowed
    err = expect_error("rate_limited", api.call, "home_counts")  # 601
    assert err.sqlstate == "PT429"
    # the failed call rolled back its own count, so the stored total stays at the limit
    total = su.execute(
        "select sum(n) from private.rate_counter where user_id = %s and action = 'home'", [user.user_id]
    ).fetchone()[0]
    assert total == LIMITS["home"]


def test_window_is_the_last_sixty_minutes(su, as_user, world):
    user = world.users["pa_a1"]
    prefill(su, user.user_id, "home", LIMITS["home"], minutes_ago=61)
    as_user("pa_a1").call("home_counts")  # an hour-old burst no longer counts
    prefill(su, user.user_id, "home", LIMITS["home"] - 1, minutes_ago=59)
    expect_error("rate_limited", as_user("pa_a1").call, "home_counts")


def test_open_functions_share_one_budget(su, as_user, world):
    user = world.users["pa_a1"]
    prefill(su, user.user_id, "open", LIMITS["open"] - 2, minutes_ago=5)
    api = as_user("pa_a1")
    api.call("open_lead", p_lead_id="T-A1-001")
    api.call("call_card", p_call_id=world.calls["T-A1-001"][0])
    expect_error("rate_limited", api.call, "lead_activity", p_lead_id="T-A1-001")


def test_limits_are_per_user(su, as_user, world):
    prefill(su, world.users["pa_a1"].user_id, "home", LIMITS["home"])
    expect_error("rate_limited", as_user("pa_a1").call, "home_counts")
    assert as_user("pa_a2").call("home_counts")["in_scope"] == len(world.scope["pa_a2"])


def test_each_call_is_counted(su, as_user, world):
    user = world.users["pa_a2"]
    api = as_user("pa_a2")
    api.call("home_counts")
    api.call("home_counts")
    api.call("list_leads")
    counts = dict(su.execute(
        "select action, sum(n) from private.rate_counter where user_id = %s group by action", [user.user_id]
    ).fetchall())
    assert counts == {"home": 2, "list": 1}


def log_rows(su, user_id):
    return su.execute(
        "select action, app_role, lead_id, filters, rows_returned from private.access_log "
        "where user_id = %s and action <> 'signin' order by id", [user_id]
    ).fetchall()


@pytest.mark.parametrize("fn", ALL_FUNCTIONS)
def test_access_log_written_where_the_design_says(su, as_user, world, fn):
    key = caller_for(fn)
    user = world.users[key]
    before = len(log_rows(su, user.user_id))
    api = as_user(key)
    # commit the call (no rollback) so the log row, if any, persists; undo side effects after
    kwargs = args_for(world, fn, key)
    try:
        if fn == "export_leads_page":
            # a real run of the caller's: its start writes the export row, the page writes nothing
            kwargs = {"p_export_id": uuid.UUID(api.call("export_leads_start")["export_id"])}
            before = len(log_rows(su, user.user_id))
        api.call(fn, **kwargs)
    finally:
        su.execute("delete from private.promise_mark")
        su.execute("delete from private.leadership_allowlist where email = 'new.leader@example.test'")
        su.execute("insert into private.leadership_allowlist (email, added_by) values ('leader@example.test', "
                   "'fixture') on conflict do nothing")
        su.execute("update private.app_user set disabled_by_admin = false, disabled_at = null, "
                   "disabled_by = null where email = 'pa.a2@example.test'")
        su.execute("delete from private.owner_alias")
        su.execute("delete from private.work_calendar where day = '2026-12-25'")
        su.execute("insert into private.work_calendar (day, is_working_day) values ('2026-12-25', true)")
        su.execute("delete from private.call_list_done")
        su.execute("delete from private.pod_leader")
    rows = log_rows(su, user.user_id)[before:]
    if fn in LOGGED:
        assert len(rows) == 1, rows
        action, role, lead_id, filters, _rows_returned = rows[0]
        assert action == LOGGED[fn]
        assert role == user.role
        if fn in ("open_lead", "lead_activity", "call_card", "mark_promise", "export_lead_start"):
            assert lead_id == kwargs.get("p_lead_id") or lead_id in world.calls
        if action == "admin":
            assert filters["fn"] == fn
    else:
        assert rows == []


def test_list_log_has_filters_and_row_count(su, as_user, world):
    user = world.users["mgr_a"]
    before = len(log_rows(su, user.user_id))
    page = as_user("mgr_a").call("list_leads", p_filters={"buckets": ["dcd", "fu"]}, p_sort="lead_id", p_size=3)
    action, role, lead_id, filters, rows_returned = log_rows(su, user.user_id)[before]
    assert (action, role, lead_id) == ("list", "manager", None)
    assert filters["filters"] == {"buckets": ["dcd", "fu"]}
    assert filters["sort"] == "lead_id" and filters["size"] == 3
    assert rows_returned == len(page["rows"])


def test_list_log_has_the_date_filter(su, as_user, world):
    """20261218002500: a date-filtered list is one list row with its filters as given (a page with a
    cursor too); a refused date filter leaves no row and no count."""
    user = world.users["mgr_a"]
    before = len(log_rows(su, user.user_id))
    api = as_user("mgr_a")
    filters = {"entry_month": "m2", "buckets": ["dcd", "fu", "int", "ni", "other"]}
    page = api.call("list_leads", p_filters=filters, p_sort="lead_id", p_size=2)
    api.call("list_leads", p_filters=filters, p_sort="lead_id", p_size=2, p_cursor=page["next_cursor"])
    rows = log_rows(su, user.user_id)[before:]
    assert [(r[0], r[3]["filters"], r[3]["page"]) for r in rows] == [("list", filters, False), ("list", filters, True)]
    counted = su.execute("select sum(n) from private.rate_counter where user_id = %s and action = 'list'",
                         [user.user_id]).fetchone()[0]
    expect_error("invalid_filter", api.call, "list_leads", p_filters={"entry_month": "m9"})
    assert len(log_rows(su, user.user_id)) == before + 2
    assert su.execute("select sum(n) from private.rate_counter where user_id = %s and action = 'list'",
                      [user.user_id]).fetchone()[0] == counted


def test_refused_calls_leave_no_log_or_count(su, as_user, world):
    """A refused call rolls back whole; nothing is half-written."""
    user = world.users["pa_a1"]
    before = len(log_rows(su, user.user_id))
    expect_error("not_found", as_user("pa_a1").call, "open_lead", p_lead_id="T-B1-001")
    assert len(log_rows(su, user.user_id)) == before
