"""20261218002500_formatted_date_filter: list_leads cut by the formatted date (entry_date), in
calendar months relative to today in India time or by a date range, and lead_filter_options with
the five month buckets, their dates and counts.

Proof:
  * On the fixture world, with invented dates spread over past, present and future months (and
    some leads without a date), every bucket and range is compared with a Python reference over
    the caller's scope, at several clocks: the IST midnight on the first of a month and at a year
    boundary, January (M-1 is last December), 31 March (M-1 is February).
  * Every bad value is refused with invalid_filter and its detail; a month with a range is refused.
  * The options' counts equal the list totals for every code and every role, and the five codes
    add up to the caller's scope.
  * Pages keep the month of their first page (the month base in the cursor), even when the clock
    passes midnight on the 1st between pages; a forged or stale month base is refused; without a
    date filter the cursor has no month base and one in it is not read.
  * Side by side: the previous texts of both functions are loaded as hub_prev.list_leads and
    hub_prev.lead_filter_options in a database of their own; with no date filter, list_leads gives
    the same JSON text (rows, cursors, totals), the same errors and the same access-log rows as
    before, page after page, for every role, sort and a spread of filters and odd cursors, and
    lead_filter_options the same JSON apart from its two new keys. The catalog entries keep their
    owner, grants, security definer and search path, and the down file puts back exactly the
    previous texts and drops the helpers (up, down, up).
"""

from __future__ import annotations

import base64
import json
import os
from contextlib import contextmanager
from datetime import date, datetime

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

import pgtest
from helpers import CLOCK, IST, ROOT, World, build_world, expect_error, list_all

NEW = "20261218002500_formatted_date_filter.sql"
MIGRATIONS = ROOT / "supabase" / "migrations"
DOWN = ROOT / "supabase" / "migrations_down" / NEW
PREV = {
    "list_leads": ("20261204000900_read_performance.sql", "create or replace function api.list_leads("),
    "lead_filter_options": ("20261215002200_pod_teams.sql", "create or replace function api.lead_filter_options("),
}
HELPERS = ("private.iso_date_filter(text, text)", "private.entry_filter(jsonb)",
           "private.entry_window(text, date, date, date)", "private.cursor_month_base(jsonb, date)")
CODES = ("m0", "m1", "m2", "m3_older", "none")
SORTS = ("priority", "last_call", "entry_date", "lead_id")
SCOPED = ["pa_a1", "pa_a2", "pa_b1", "pa_solo", "pa_bulk", "mgr_a", "mgr_b", "mgr_top", "leader", "admin"]

# Invented formatted dates, given to the fixture leads in turn (sorted by lead id). Against the
# fixture clock (2 December 2026) they cover M0 (the 1st, the 31st, and future dates), M-1, M-2,
# M-3 and older, and leads without a date; the 2027 dates serve the January and March clocks.
DATES = [None, date(2026, 12, 1), date(2026, 12, 31), date(2027, 1, 15), date(2026, 11, 30), date(2026, 11, 1),
         date(2026, 10, 31), date(2026, 10, 1), date(2026, 9, 30), date(2026, 2, 28), date(2026, 1, 15),
         date(2025, 12, 31), date(2027, 2, 10), date(2027, 3, 31), date(2027, 3, 1), date(2026, 12, 2)]


# ---------------------------------------------------------------------------
# Reference and setup
# ---------------------------------------------------------------------------

def ist_day(clock: str) -> date:
    return datetime.fromisoformat(clock).astimezone(IST).date()


def bucket(d: date | None, today: date) -> str:
    if d is None:
        return "none"
    months = (today.year - d.year) * 12 + (today.month - d.month)
    return "m0" if months <= 0 else "m1" if months == 1 else "m2" if months == 2 else "m3_older"


def assign_dates(su, leads) -> dict[str, date | None]:
    dates = {lead: DATES[i % len(DATES)] for i, lead in enumerate(sorted(leads))}
    su.execute(
        "update private.lead l set entry_date = v.d from unnest(%s::text[], %s::date[]) as v (id, d) "
        "where l.lead_id = v.id", [list(dates), list(dates.values())])
    return dates


@pytest.fixture
def dated(su, world: World):
    """The invented dates on the fixture leads for one test; the fixture's own dates come back after."""
    before = su.execute("select lead_id, entry_date from private.lead").fetchall()
    try:
        yield assign_dates(su, world.leads)
    finally:
        su.execute(
            "update private.lead l set entry_date = v.d from unnest(%s::text[], %s::date[]) as v (id, d) "
            "where l.lead_id = v.id", [[r[0] for r in before], [r[1] for r in before]])


@pytest.fixture(autouse=True)
def _no_log_left_behind(request):
    """The access-log rows these tests write on the shared fixture database go again, so tests that
    count a user's whole log are not affected by the order the files run in."""
    if "su" not in request.fixturenames and "as_user" not in request.fixturenames:
        yield
        return
    su = request.getfixturevalue("su")
    seen = su.execute("select coalesce(max(id), 0) from private.access_log").fetchone()[0]
    yield
    su.execute("delete from private.access_log where id > %s", [seen])


@contextmanager
def clock(su, at: str):
    su.execute("update private.app_flag set value = %s where name = 'clock_override'", [Jsonb(at)])
    try:
        yield ist_day(at)
    finally:
        su.execute("update private.app_flag set value = %s where name = 'clock_override'", [Jsonb(CLOCK)])


def ids(api, filters, sort="priority", size=100) -> list[str]:
    return [r["lead_id"] for r in list_all(api, filters, sort=sort, size=size)]


def expected(world: World, key: str, dates: dict, today: date, code: str) -> set[str]:
    return {lead for lead in world.scope[key] if bucket(dates[lead], today) == code}


def in_range(world: World, key: str, dates: dict, lo: date | None, hi: date | None) -> set[str]:
    return {lead for lead in world.scope[key]
            if dates[lead] is not None and (lo is None or dates[lead] >= lo) and (hi is None or dates[lead] <= hi)}


def b64(obj) -> str:
    return base64.b64encode(json.dumps(obj).encode()).decode()


def unb64(cursor: str) -> dict:
    return json.loads(base64.b64decode(cursor))


# ---------------------------------------------------------------------------
# Buckets
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("before, after", [
    ("2026-12-31T18:29:59Z", "2026-12-31T18:30:00Z"),  # 23:59:59 IST 31 Dec, then 00:00 IST 1 Jan
    ("2026-11-30T18:29:59Z", "2026-11-30T18:30:00Z"),  # the first of a month inside a year
])
def test_buckets_follow_the_ist_calendar_month(su, as_user, world, dated, before, after):
    api = as_user("leader")
    for at in (before, after):
        with clock(su, at) as today:
            for code in CODES:
                assert set(ids(api, {"entry_month": code})) == expected(world, "leader", dated, today, code), (at, code)
    # spelled out: a lead dated on the last day of the month moves from M0 to M-1 at IST midnight
    last_day = date(2026, 12, 31) if before.startswith("2026-12") else date(2026, 11, 30)
    lead = min(k for k, d in dated.items() if d == last_day)
    with clock(su, before):
        assert lead in ids(api, {"entry_month": "m0"})
    with clock(su, after):
        assert lead in ids(api, {"entry_month": "m1"}) and lead not in ids(api, {"entry_month": "m0"})


def test_m0_includes_future_dates(as_user, world, dated):
    got = set(ids(as_user("leader"), {"entry_month": "m0"}))
    future = {k for k, d in dated.items() if d is not None and d > date(2026, 12, 2)}
    assert future and future <= got
    assert got == expected(world, "leader", dated, date(2026, 12, 2), "m0")


def test_null_is_only_in_none(as_user, world, dated):
    api = as_user("leader")
    nulls = {k for k, d in dated.items() if d is None}
    assert set(ids(api, {"entry_month": "none"})) == nulls and nulls
    for code in ("m0", "m1", "m2", "m3_older"):
        assert not nulls & set(ids(api, {"entry_month": code}))
    assert not nulls & set(ids(api, {"entry_from": "2000-01-01", "entry_to": "2100-12-31"}))


def test_m3_older_is_open_ended(as_user, world, dated):
    got = set(ids(as_user("leader"), {"entry_month": "m3_older"}))
    assert got == {k for k, d in dated.items() if d is not None and d < date(2026, 10, 1)}
    assert {dated[k] for k in got} >= {date(2025, 12, 31), date(2026, 9, 30)}


def test_january_m1_is_last_december(su, as_user, world, dated):
    with clock(su, "2027-01-10T12:00:00+05:30") as today:
        got = set(ids(as_user("leader"), {"entry_month": "m1"}))
        assert got == {k for k, d in dated.items() if d is not None and date(2026, 12, 1) <= d <= date(2026, 12, 31)}
        assert got == expected(world, "leader", dated, today, "m1")
        options = as_user("leader").call("lead_filter_options")["entry_months"]
        assert options[1] == {"code": "m1", "from": "2026-12-01", "to": "2026-12-31", "leads": len(got)}


def test_31_march_m1_is_february(su, as_user, world, dated):
    with clock(su, "2027-03-31T20:00:00+05:30") as today:
        got = set(ids(as_user("leader"), {"entry_month": "m1"}))
        assert got == {k for k, d in dated.items() if d == date(2027, 2, 10)} and got
        assert got == expected(world, "leader", dated, today, "m1")
        options = as_user("leader").call("lead_filter_options")["entry_months"]
        assert [(o["code"], o["from"], o["to"]) for o in options] == [
            ("m0", "2027-03-01", None), ("m1", "2027-02-01", "2027-02-28"), ("m2", "2027-01-01", "2027-01-31"),
            ("m3_older", None, "2026-12-31"), ("none", None, None)]


# ---------------------------------------------------------------------------
# Ranges
# ---------------------------------------------------------------------------

def test_range_is_inclusive_both_ends(as_user, world, dated):
    api = as_user("leader")
    got = set(ids(api, {"entry_from": "2026-10-31", "entry_to": "2026-11-30"}))
    assert got == in_range(world, "leader", dated, date(2026, 10, 31), date(2026, 11, 30))
    assert {dated[k] for k in got} == {date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 30)}
    one_day = set(ids(api, {"entry_from": "2026-12-01", "entry_to": "2026-12-01"}))
    assert one_day == {k for k, d in dated.items() if d == date(2026, 12, 1)} and one_day


def test_open_ranges(as_user, world, dated):
    api = as_user("leader")
    assert set(ids(api, {"entry_from": "2027-01-15"})) == in_range(world, "leader", dated, date(2027, 1, 15), None)
    assert set(ids(api, {"entry_to": "2025-12-31"})) == in_range(world, "leader", dated, None, date(2025, 12, 31))
    assert set(ids(api, {"entry_from": "2026-12-02", "entry_to": None})) == in_range(
        world, "leader", dated, date(2026, 12, 2), None)


def test_range_excludes_nulls(as_user, world, dated):
    got = set(ids(as_user("leader"), {"entry_to": "2100-12-31"}))
    assert got == {k for k, d in dated.items() if d is not None}


@pytest.mark.parametrize("filters, detail", [
    ({"entry_month": "m4"}, "entry_month"),
    ({"entry_month": "M1"}, "entry_month"),
    ({"entry_month": ""}, "entry_month"),
    ({"entry_month": "m3"}, "entry_month"),
    ({"entry_month": "m3_older_x"}, "entry_month"),
    ({"entry_month": 1}, "entry_month"),
    ({"entry_month": ["m1"]}, "entry_month"),
    ({"entry_from": "2026-13-01"}, "entry_from"),
    ({"entry_from": "2026-02-30"}, "entry_from"),
    ({"entry_from": "1999-12-31"}, "entry_from"),
    ({"entry_to": "2101-01-01"}, "entry_to"),
    ({"entry_from": "20261101"}, "entry_from"),
    ({"entry_from": "2026-1-01"}, "entry_from"),
    ({"entry_from": "2026-11-01T00:00"}, "entry_from"),
    ({"entry_from": " 2026-11-01"}, "entry_from"),
    ({"entry_from": "２０２６-11-01"}, "entry_from"),
    ({"entry_from": ""}, "entry_from"),
    ({"entry_from": 20261101}, "entry_from"),
    ({"entry_to": ["2026-11-01"]}, "entry_to"),
    ({"entry_to": {"d": "2026-11-01"}}, "entry_to"),
    ({"entry_to": "2026-11-31"}, "entry_to"),
    ({"entry_from": "2026-11-15", "entry_to": "2026-11-14"}, "entry_range"),
    ({"entry_month": "m1", "entry_from": "2026-11-01"}, "entry_both"),
    ({"entry_month": "m1", "entry_to": "2026-11-30"}, "entry_both"),
    ({"entry_month": "none", "entry_from": "2026-11-01", "entry_to": "2026-11-30"}, "entry_both"),
    ({"entry_month": "none", "entry_to": "2026-11-30"}, "entry_both"),
])
def test_bad_values_refused(as_user, filters, detail):
    err = expect_error("invalid_filter", as_user("leader").call, "list_leads", p_filters=filters)
    assert err.detail == detail and err.sqlstate == "22023"


def test_leap_day_and_limits_are_real_dates(as_user):
    api = as_user("leader")
    for value in ("2028-02-29", "2000-01-01", "2100-12-31"):
        assert api.call("list_leads", p_filters={"entry_from": value})["total"] >= 0
    expect_error("invalid_filter", api.call, "list_leads", p_filters={"entry_from": "2027-02-29"})


# ---------------------------------------------------------------------------
# With the other filters, counts, scope and paging
# ---------------------------------------------------------------------------

OTHER_FILTERS = [{}, {"buckets": ["dcd", "fu"]}, {"statuses": ["Synthetic status ni"]},
                 {"stages": ["going_quiet", "not_interested", "other_status"]}, {"todo": "today"},
                 {"todo": "promise"}, {"personas": ["P01", "PROV"]}, {"enrolled": False}, {"enrolled": True},
                 {"prior_customer": True}, {"pod": "Pod North"}, "pa"]


@pytest.mark.parametrize("other", OTHER_FILTERS, ids=lambda f: json.dumps(f))
def test_combines_with_every_filter(as_user, world, dated, other):
    api = as_user("leader")
    other = {"pa": world.person_ids["pa_bulk"]} if other == "pa" else other
    base = list_all(api, other)
    for date_filter in ({"entry_month": "m1"}, {"entry_month": "m0"}, {"entry_month": "none"},
                        {"entry_from": "2026-10-01", "entry_to": "2026-11-15"}):
        got = ids(api, {**other, **date_filter})
        if "entry_month" in date_filter:
            want = [r["lead_id"] for r in base
                    if bucket(dated[r["lead_id"]], date(2026, 12, 2)) == date_filter["entry_month"]]
        else:
            want = [r["lead_id"] for r in base if dated[r["lead_id"]] is not None
                    and date(2026, 10, 1) <= dated[r["lead_id"]] <= date(2026, 11, 15)]
        assert got == want, (other, date_filter)  # same rows, same order
        assert all(date.fromisoformat(r["entry_date"]) == dated[r["lead_id"]]
                   for r in list_all(api, {**other, **date_filter}) if r["entry_date"])


@pytest.mark.parametrize("key", SCOPED)
def test_option_counts_match_list_totals(as_user, world, dated, key):
    api = as_user(key)
    options = api.call("lead_filter_options")
    months = options["entry_months"]
    assert [m["code"] for m in months] == list(CODES)
    assert [(m["from"], m["to"]) for m in months] == [
        ("2026-12-01", None), ("2026-11-01", "2026-11-30"), ("2026-10-01", "2026-10-31"), (None, "2026-09-30"),
        (None, None)]
    for m in months:
        total = api.call("list_leads", p_filters={"entry_month": m["code"]}, p_size=1)["total"]
        assert m["leads"] == total == len(expected(world, key, dated, date(2026, 12, 2), m["code"])), (key, m)
    assert sum(m["leads"] for m in months) == options["total"] == len(world.scope[key])
    present = [dated[k] for k in world.scope[key] if dated[k] is not None]
    assert options["entry_dates"] == {"min": min(present).isoformat() if present else None,
                                      "max": max(present).isoformat() if present else None}


def test_options_for_a_pod_keep_the_whole_scope(as_user):
    """The month counts are over the caller's scope, like every option: p_pod narrows only pas."""
    api = as_user("leader")
    assert api.call("lead_filter_options", p_pod="Pod North")["entry_months"] == \
        api.call("lead_filter_options")["entry_months"]


def test_options_with_no_leads(as_user):
    options = as_user("mgr_top").call("lead_filter_options", rollback=True,
                                      setup=[("update private.lead set manager_person_id = null "
                                              "where lead_id = 'T-MA-001'", [])])
    assert [m["leads"] for m in options["entry_months"]] == [0] * 5
    assert options["entry_dates"] == {"min": None, "max": None}


@pytest.mark.parametrize("key", ["pa_a1", "pa_b1", "mgr_a", "mgr_top"])
def test_a_date_filter_never_widens_scope(as_user, world, dated, key):
    api = as_user(key)
    seen: set[str] = set()
    for code in CODES:
        got = set(ids(api, {"entry_month": code}))
        assert got <= world.scope[key]
        seen |= got
    assert seen == world.scope[key]
    assert set(ids(api, {"entry_from": "2000-01-01"})) <= world.scope[key]
    assert set(ids(api, {"entry_month": "m0", "pa": world.person_ids["pa_bulk"]})) <= world.scope[key]


@pytest.mark.parametrize("sort", SORTS)
@pytest.mark.parametrize("filters", [{"entry_month": "m0"}, {"entry_month": "m3_older"},
                                     {"entry_from": "2026-01-01", "entry_to": "2026-12-31"}])
def test_keyset_returns_every_row_once(as_user, world, dated, sort, filters):
    api = as_user("leader")
    reference = ids(api, filters, sort=sort, size=100)
    for size in (1, 7):
        paged = ids(api, filters, sort=sort, size=size)
        assert paged == reference and len(paged) == len(set(paged))
    if "entry_month" in filters:
        assert set(reference) == expected(world, "leader", dated, date(2026, 12, 2), filters["entry_month"])


def test_pages_keep_their_month(su, as_user, world, dated):
    """Page 1 at 23:59 IST on 30 November with M0, the clock passes midnight, the next pages from
    page 1's cursor: together they are the list as it was at 23:59. A new first page uses December."""
    api = as_user("leader")
    first_at, then_at = "2026-11-30T18:29:00Z", "2026-11-30T18:30:00Z"
    with clock(su, first_at) as first_day:
        # newest formatted date first: a sort key that does not move at midnight (the to-do
        # priority may, so its pages are not compared across the clock change)
        one_shot = ids(api, {"entry_month": "m0"}, sort="entry_date", size=100)
        page = api.call("list_leads", p_filters={"entry_month": "m0"}, p_sort="entry_date", p_size=4)
    assert set(one_shot) == expected(world, "leader", dated, first_day, "m0")
    assert unb64(page["next_cursor"])["mb"] == "2026-11-01"
    rows = [r["lead_id"] for r in page["rows"]]
    with clock(su, then_at) as then_day:
        cursor = page["next_cursor"]
        while cursor:
            page = api.call("list_leads", p_filters={"entry_month": "m0"}, p_sort="entry_date", p_size=4,
                            p_cursor=cursor)
            rows += [r["lead_id"] for r in page["rows"]]
            if page["next_cursor"]:
                assert unb64(page["next_cursor"])["mb"] == "2026-11-01"
            cursor = page["next_cursor"]
        assert rows == one_shot
        fresh = api.call("list_leads", p_filters={"entry_month": "m0"}, p_sort="entry_date", p_size=4)
        assert unb64(fresh["next_cursor"])["mb"] == "2026-12-01"
        assert set(ids(api, {"entry_month": "m0"})) == expected(world, "leader", dated, then_day, "m0") != set(one_shot)


def cursor_for(api, filters, sort="lead_id") -> dict:
    return unb64(api.call("list_leads", p_filters=filters, p_sort=sort, p_size=3)["next_cursor"])


@pytest.mark.parametrize("mb", ["2026-12-02", "2026-12-1", "2026-13-01", "2026-00-01", "0000-12-01", "2026-08-01",
                                "2027-03-01", "1999-12-01", 20261201, None, ["2026-12-01"], "", "2026-12-01x",
                                "２０２６-12-01"])
def test_forged_or_stale_month_base_is_refused(as_user, dated, mb):
    api = as_user("leader")
    cursor = {**cursor_for(api, {"entry_month": "m1"}), "mb": mb}
    expect_error("invalid_cursor", api.call, "list_leads", p_filters={"entry_month": "m1"}, p_sort="lead_id",
                 p_cursor=b64(cursor))
    expect_error("invalid_cursor", api.call, "list_leads", p_filters={"entry_from": "2026-01-01"}, p_sort="lead_id",
                 p_cursor=b64(cursor))


@pytest.mark.parametrize("mb", ["2026-10-01", "2026-11-01", "2026-12-01", "2027-01-01", "2027-02-01"])
def test_a_month_base_within_two_months_is_used(as_user, world, dated, mb):
    api = as_user("leader")
    cursor = {**cursor_for(api, {"entry_month": "m1"}), "mb": mb}
    rows = api.call("list_leads", p_filters={"entry_month": "m1"}, p_sort="lead_id", p_size=100,
                    p_cursor=b64(cursor))["rows"]
    base = date.fromisoformat(mb)
    want = sorted(k for k in world.scope["leader"]
                  if bucket(dated[k], base) == "m1" and k > cursor["id"])
    assert [r["lead_id"] for r in rows] == want


def test_a_cursor_without_month_base_uses_today(as_user, world, dated):
    api = as_user("leader")
    cursor = cursor_for(api, {"entry_month": "m1"})
    del cursor["mb"]
    rows = api.call("list_leads", p_filters={"entry_month": "m1"}, p_sort="lead_id", p_size=100,
                    p_cursor=b64(cursor))["rows"]
    want = sorted(k for k in expected(world, "leader", dated, date(2026, 12, 2), "m1") if k > cursor["id"])
    assert [r["lead_id"] for r in rows] == want


def test_without_a_date_filter_the_cursor_has_no_month_base(as_user, dated):
    api = as_user("leader")
    cursor = cursor_for(api, {"buckets": ["dcd", "fu"]})
    assert set(cursor) == {"kind", "k", "id"}
    plain = api.call("list_leads", p_filters={}, p_sort="lead_id", p_size=5, p_cursor=b64(cursor))
    # an mb in it, even a forged one, is not read
    for mb in ("2026-12-01", "1999-01-01", 5):
        again = api.call("list_leads", p_filters={}, p_sort="lead_id", p_size=5, p_cursor=b64({**cursor, "mb": mb}))
        assert again == plain


def test_list_returns_entry_dates_as_stored(as_user, dated):
    rows = list_all(as_user("leader"), {"entry_month": "m0"})
    assert rows and all(r["entry_date"] is not None for r in rows)
    assert all(r["entry_date"] is None for r in list_all(as_user("leader"), {"entry_month": "none"}))


# ---------------------------------------------------------------------------
# Previous and new texts side by side, catalog, up and down
# ---------------------------------------------------------------------------

def function_text(path, head: str) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(head)
    end = text.index("\n$$;\n", start) + len("\n$$;\n")
    return text[start:end]


def catalog(url: str) -> dict:
    with psycopg.connect(url) as conn:
        return {name: conn.execute(
            """select p.prosrc, p.proacl::text, p.prosecdef, p.proconfig, pg_get_userbyid(p.proowner), p.provolatile,
                      pg_get_function_arguments(p.oid), pg_get_function_result(p.oid)
               from pg_proc p join pg_namespace n on n.oid = p.pronamespace
               where n.nspname = 'api' and p.proname = %s""", [name]).fetchall() for name in PREV}


def helpers_present(url: str) -> list[bool]:
    with psycopg.connect(url) as conn:
        return [conn.execute("select to_regprocedure(%s) is not null", [h]).fetchone()[0] for h in HELPERS]


def load_prev(url: str) -> None:
    with psycopg.connect(url) as conn:
        conn.execute("create schema hub_prev authorization hub_api")
        conn.execute("grant usage on schema hub_prev to authenticated")
        conn.execute("set role hub_api")
        for name, (file, head) in PREV.items():
            conn.execute(function_text(MIGRATIONS / file, head).replace(
                f"function api.{name}(", f"function hub_prev.{name}(", 1))
            conn.execute(sql.SQL("revoke all on function hub_prev.{} from public").format(sql.Identifier(name)))
            conn.execute(sql.SQL("grant execute on function hub_prev.{} to authenticated").format(sql.Identifier(name)))
        conn.execute("reset role")
        conn.commit()


@pytest.fixture(scope="module")
def pair(server):
    name = f"hub_test_{os.getpid()}_fdate"
    files = pgtest.migration_files()
    assert NEW in [p.name for p in files], f"{NEW} is missing"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        pgtest.apply_files(url, [p for p in files if p.name < NEW])
        with psycopg.connect(url, autocommit=True) as su:
            with su.transaction():
                world = build_world(su)
            assign_dates(su, world.leads)
            su.execute("update private.rate_limit set per_hour = 1000000")
        before = catalog(url)
        assert helpers_present(url) == [False] * 4
        pgtest.apply_files(url, [p for p in files if p.name == NEW])
        after = catalog(url)
        load_prev(url)
        yield url, world, before, after
    finally:
        pgtest.drop_database(server, name)


def claims(world: World, key: str) -> str:
    user = world.users[key]
    return json.dumps({"sub": str(user.user_id), "role": "authenticated", "aud": "authenticated",
                       "email": user.email})


def run(conn, schema: str, fn: str, args: dict) -> tuple:
    query = sql.SQL("select {}.{}({})::text").format(
        sql.Identifier(schema), sql.Identifier(fn),
        sql.SQL(", ").join(sql.SQL("{} => %s").format(sql.Identifier(k)) for k in args))
    values = [Jsonb(v) if isinstance(v, (dict, list)) else v for v in args.values()]
    try:
        with conn.transaction():
            return ("ok", conn.execute(query, values).fetchone()[0])
    except psycopg.Error as exc:
        return ("error", exc.sqlstate, exc.diag.message_primary, exc.diag.message_detail)


def both(conn, world: World, key: str, fn: str, args: dict) -> dict[str, tuple]:
    """Previous and new in one transaction as the same user, each with the log rows it wrote; rolled back."""
    out = {}
    with conn.transaction(force_rollback=True):
        conn.execute("select set_config('request.jwt.claims', %s, true)", [claims(world, key)])
        for schema in ("hub_prev", "api"):
            seen = conn.execute("select coalesce(max(id), 0) from private.access_log").fetchone()[0]
            conn.execute("set local role authenticated")
            result = run(conn, schema, fn, args)
            conn.execute("reset role")
            logged = [r[0] for r in conn.execute(
                "select to_jsonb(a) - 'id' - 'at' from private.access_log a where a.id > %s order by a.id", [seen])]
            out[schema] = (result, logged)
    return out


ACTORS = ["leader", "admin", "mgr_a", "mgr_b", "mgr_top", "pa_a1", "pa_bulk", "pa_solo", "nobody", "pa_disabled"]
SAME_FILTERS = [{}, {"buckets": ["dcd", "fu", "int", "ni"]}, {"todo": "today"}, {"todo": "promise"},
                {"stages": ["overdue", "due_today", "promise_open", "going_quiet"]}, {"personas": ["P01", "PROV"]},
                {"enrolled": False, "prior_customer": False}, {"pod": "Pod South"},
                {"buckets": []}, {"nope": 1}, {"pod": ["x"]}]


def test_previous_and_new_lists_are_identical(pair):
    url, world, _before, _after = pair
    pages = 0
    with psycopg.connect(url, autocommit=True) as conn:
        for key in ACTORS:
            for sort in SORTS:
                for filters in SAME_FILTERS:
                    cursor = None
                    for _ in range(200):
                        args = {"p_filters": filters, "p_sort": sort, "p_cursor": cursor, "p_size": 17}
                        got = both(conn, world, key, "list_leads", args)
                        assert got["api"] == got["hub_prev"], (key, sort, filters, cursor)
                        pages += 1
                        if got["api"][0][0] != "ok":
                            break
                        cursor = json.loads(got["api"][0][1])["next_cursor"]
                        if cursor is None:
                            break
                        assert "mb" not in unb64(cursor)
    assert pages > 600


def test_previous_and_new_agree_on_odd_cursors(pair):
    url, world, _before, _after = pair
    odd = [{"kind": "list:lead_id", "k": 0, "id": "T-B1-001"},
           {"kind": "list:lead_id", "k": 0, "id": "T-B1-001", "mb": "2026-12-01"},
           {"kind": "list:lead_id", "k": 0, "id": "T-B1-001", "mb": "not a date"},
           {"kind": "list:lead_id", "k": 0, "id": "T-B1-001", "mb": 3},
           {"kind": "list:priority", "k": 5, "id": "T-A1-003", "mb": "1999-01-01"},
           {"kind": "list:lead_id", "k": "0", "id": "T-B1-001"},
           {"kind": "list:lead_id", "k": 0, "id": "bad id!"},
           {"kind": "search", "k": 0, "id": "T-B1-001"}]
    seen = set()
    with psycopg.connect(url, autocommit=True) as conn:
        for key in ("leader", "mgr_a", "pa_bulk", "nobody"):
            for cursor in [b64(c) for c in odd] + ["not base64 !", "e30="]:
                for sort in ("lead_id", "priority"):
                    args = {"p_filters": {}, "p_sort": sort, "p_cursor": cursor, "p_size": 5}
                    got = both(conn, world, key, "list_leads", args)
                    assert got["api"] == got["hub_prev"], (key, cursor, sort)
                    seen.add(got["api"][0][0] if got["api"][0][0] == "ok" else got["api"][0][2])
    assert seen == {"ok", "invalid_cursor", "not_authorised"}


def test_previous_and_new_filter_options_differ_only_by_the_new_keys(pair):
    url, world, _before, _after = pair
    with psycopg.connect(url, autocommit=True) as conn:
        for key in ACTORS:
            for pod in (None, "Pod North", "Pod Nowhere", ""):
                got = both(conn, world, key, "lead_filter_options", {"p_pod": pod})
                prev, new = got["hub_prev"], got["api"]
                assert new[1] == prev[1] == [], key  # not logged, before or after
                if prev[0][0] != "ok":
                    assert new[0] == prev[0], (key, pod)
                    continue
                prev_json, new_json = json.loads(prev[0][1]), json.loads(new[0][1])
                assert set(new_json) - set(prev_json) == {"entry_months", "entry_dates"}
                assert {k: v for k, v in new_json.items() if k not in ("entry_months", "entry_dates")} == prev_json
                assert sum(m["leads"] for m in new_json["entry_months"]) == new_json["total"]


def test_catalog_entries_keep_everything_but_the_text(pair):
    _url, _world, before, after = pair
    for name in PREV:
        (b,), (a,) = before[name], after[name]
        assert a[0] != b[0], f"{name} was not replaced"
        assert a[1:] == b[1:], name
        assert a[2] is True and a[3] == ['search_path=""'] and a[4] == "hub_api" and a[5] == "v"


def test_up_down_up(pair):
    url, _world, before, after = pair
    down = DOWN.read_text(encoding="utf-8")
    for name, (file, head) in PREV.items():
        assert function_text(MIGRATIONS / file, head) in down, name
    pgtest.apply_files(url, [DOWN])
    try:
        assert catalog(url) == before
        assert helpers_present(url) == [False] * 4
    finally:
        pgtest.apply_files(url, [MIGRATIONS / NEW])
    assert catalog(url) == after
    assert helpers_present(url) == [True] * 4
