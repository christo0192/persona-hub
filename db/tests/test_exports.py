"""20261219002600_exports: export to Excel, the server side.

api.export_leads_start counts the leads a Leads-page export holds (the filters and sort checked
exactly as api.list_leads checks them) and opens a run; api.export_leads_page hands the run's
leads over in lead-id order, 2,000 a page; api.export_lead_start opens a run for one lead.

Proof:
  * On the fixture world plus some 4,300 invented leads (so a run has several pages), the start's
    total equals list_leads' total for every filter key (the formatted-date ones too) and every
    kind of caller; the pages hold exactly list_leads' leads, each once, with the same values field
    by field (the to-do state and the open-promise date included, with marked, kept and default-dated
    promises); sorted by (sort_key, lead_id) they are in list_leads' order for every sort.
  * The same bad filters and sorts are refused with the same errors and details by both.
  * Scope, run ownership, the one-forward-pass cursor rule, the repeated last page, the end of a
    run, expiry after 30 minutes, a user disabled mid-run, a manager who loses a report mid-run,
    the cap, the audit rows, the flags, the rate limit, the pinned day across midnight on the 1st
    and the prune of old runs.
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

import pgtest
from helpers import CLOCK, IST, Api, World, build_world, expect_error, list_all

SORTS = ("priority", "last_call", "entry_date", "lead_id")
ROLES = ["pa_a1", "pa_b1", "pa_bulk", "mgr_a", "mgr_b", "mgr_top", "leader", "admin"]
BULK = 4300  # invented leads X-00001 ... owned in turn by pa_b1 and pa_bulk (both managed by mgr_b)
FIELDS = ("lead_id", "entry_date", "role_domain", "experience_band", "city", "persona_code", "persona_suggested",
          "lead_status", "status_bucket", "enrolled", "prior_customer", "todo_state", "promise_due",
          "followup_on", "last_call_at", "calls", "connected_calls", "owner_name", "pod")


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def bulk(db_url: str, world: World):
    """Invented leads for this module only: every bucket and stage, ties in every sort key, leads
    without a persona row, formatted dates from September to December (and none), open promises with
    stated and default due dates, kept promises. Gone again after the module."""
    pb1, pbulk, mgr_b = (world.person_ids[k] for k in ("pa_b1", "pa_bulk", "mgr_b"))
    with psycopg.connect(db_url, autocommit=True) as su:
        with su.transaction():
            su.execute(
                """insert into private.lead (lead_id, owner_name_raw, owner_person_id, manager_person_id, pod,
                       lead_status, status_bucket, stage, entry_date, enrolled, prior_customer, n_attempts,
                       n_connected, first_attempt_at, last_attempt_at, last_connected_at, followup_on, recontact_on,
                       role_domain, experience_band, city)
                   select 'X-' || lpad(i::text, 5, '0'), 'bulk', case when i %% 2 = 0 then %(pb1)s else %(pbulk)s end,
                          %(mgr)s, 'Pod South',
                          'Synthetic status ' || (array['dcd', 'fu', 'int', 'ni', 'other'])[1 + i %% 5],
                          (array['dcd', 'fu', 'int', 'ni', 'other'])[1 + i %% 5],
                          case when i %% 19 = 0 then 'enrolled' when i %% 17 = 0 then 'later'
                               else (array['followup', 'followup', 'rte', 'lost', 'new'])[1 + i %% 5] end,
                          case when i %% 13 = 0 then null else date '2026-09-01' + (i %% 120) end,
                          i %% 23 = 0, i %% 9 = 0,
                          case when i %% 11 = 0 then 0 else 1 + i %% 4 end,
                          case when i %% 11 = 0 then 0 else i %% 2 end,
                          case when i %% 11 = 0 then null else timestamptz '2026-11-01 10:00+05:30' end,
                          case when i %% 11 = 0 or i %% 6 = 0 then null
                               else timestamptz '2026-11-20 10:00+05:30' + (i %% 200) * interval '1 hour' end,
                          case when i %% 11 = 0 or i %% 4 = 0 then null
                               else timestamptz '2026-11-27 10:00+05:30' + (i %% 6) * interval '1 day' end,
                          case when i %% 3 = 0 then date '2026-11-25' + (i %% 14) end,
                          case when i %% 17 = 0 then date '2026-11-30' + (i %% 5) end,
                          'Synthetic domain ' || (i %% 4), 'Band ' || (i %% 3), 'Sample City ' || (i %% 5)
                   from generate_series(1, %(n)s) as g (i)""",
                {"pb1": pb1, "pbulk": pbulk, "mgr": mgr_b, "n": BULK})
            su.execute(
                """insert into private.lead_persona (lead_id, persona_code, persona_suggested, method)
                   select 'X-' || lpad(i::text, 5, '0'),
                          (array['P01', 'P02', 'P03', 'PROV', 'NCP', 'LOG', 'NMP', 'INSUF'])[1 + i %% 8],
                          case when i %% 8 = 3 then 'P02' end, 'fixture'
                   from generate_series(1, %s) as g (i) where i %% 10 <> 0""", [BULK])
            su.execute(
                """insert into private.promise (lead_id, promise_key, made_by, what, made_on, due_on, due_source, state)
                   select 'X-' || lpad(i::text, 5, '0'), 'pk-a', 'advisor', 'Send the synthetic brochure',
                          date '2026-11-20' + (i %% 9),
                          case when i %% 2 = 0 then date '2026-11-28' + (i %% 9) end,
                          case when i %% 2 = 0 then 'stated' else 'default_2_working_days' end,
                          case when i %% 5 = 4 then 'kept_in_call' else 'open' end
                   from generate_series(1, %s) as g (i) where i %% 7 in (0, 3, 4)""", [BULK])
            su.execute(
                """insert into private.promise (lead_id, promise_key, made_by, what, made_on, due_on, due_source)
                   select 'X-' || lpad(i::text, 5, '0'), 'pk-b', 'lead', 'Share the synthetic offer',
                          date '2026-11-24', date '2026-12-01' + (i %% 4), 'stated'
                   from generate_series(1, %s) as g (i) where i %% 14 = 0""", [BULK])
    ids = {f"X-{i:05d}": ("pa_b1" if i % 2 == 0 else "pa_bulk") for i in range(1, BULK + 1)}
    try:
        yield ids
    finally:
        with psycopg.connect(db_url, autocommit=True) as su:
            su.execute("delete from private.lead where lead_id like 'X-%'")
            su.execute("delete from private.export_run")


def scope_of(world: World, bulk: dict, key: str) -> set[str]:
    extra = {lead for lead, owner in bulk.items()
             if world.users[key].role in ("leadership", "admin") or owner == key or key == "mgr_b"}
    return world.scope[key] | extra


@pytest.fixture(autouse=True)
def _no_log_left_behind(request):
    """The log rows and runs written here go again, so tests elsewhere that count a user's log are
    not affected by the order the files run in."""
    if "su" not in request.fixturenames:
        yield
        return
    su = request.getfixturevalue("su")
    seen = su.execute("select coalesce(max(id), 0) from private.access_log").fetchone()[0]
    yield
    su.execute("delete from private.access_log where id > %s", [seen])
    su.execute("delete from private.export_run")


@contextmanager
def clock(su, at: str):
    su.execute("update private.app_flag set value = %s where name = 'clock_override'", [Jsonb(at)])
    try:
        yield
    finally:
        su.execute("update private.app_flag set value = %s where name = 'clock_override'", [Jsonb(CLOCK)])


@contextmanager
def flag(su, name: str, value):
    old = su.execute("select value from private.app_flag where name = %s", [name]).fetchone()
    if value is None:
        su.execute("delete from private.app_flag where name = %s", [name])
    else:
        su.execute("insert into private.app_flag (name, value) values (%s, %s) "
                   "on conflict (name) do update set value = excluded.value", [name, Jsonb(value)])
    try:
        yield
    finally:
        if old is None:
            su.execute("delete from private.app_flag where name = %s", [name])
        else:
            su.execute("insert into private.app_flag (name, value) values (%s, %s) "
                       "on conflict (name) do update set value = excluded.value", [name, Jsonb(old[0])])


def start(api, filters=None, sort="priority") -> dict:
    return api.call("export_leads_start", p_filters=filters or {}, p_sort=sort)


def page(api, export_id, after=None) -> dict:
    return api.call("export_leads_page", p_export_id=None if export_id is None else uuid.UUID(str(export_id)),
                    p_after=after)


def export_all(api, filters=None, sort="priority") -> tuple[dict, list[dict], int]:
    s = start(api, filters, sort)
    assert s["ok"] is True, s
    rows: list[dict] = []
    after = None
    for n in range(1, 200):
        p = page(api, s["export_id"], after)
        assert len(p["rows"]) <= 2000
        rows.extend(p["rows"])
        assert p["sent"] == len(rows) and p["planned"] == s["total"] and p["cap"] == s["cap"]
        after = p["next_after"]
        if after is None:
            assert p["more_exist"] is False
            return s, rows, n
    raise AssertionError("the export did not end")


def run_row(su, export_id) -> dict:
    row = su.execute("select to_jsonb(r) from private.export_run r where r.export_id = %s",
                     [uuid.UUID(str(export_id))]).fetchone()
    return row[0] if row else None


def log_rows(su, user_id, since: int) -> list[tuple]:
    return su.execute(
        "select action, lead_id, filters, rows_returned from private.access_log "
        "where user_id = %s and id > %s order by id", [user_id, since]).fetchall()


def last_log_id(su) -> int:
    return su.execute("select coalesce(max(id), 0) from private.access_log").fetchone()[0]


def ordered(rows: list[dict]) -> list[str]:
    """The table's order from rows in arrival order: a stable sort by sort_key alone, so ties keep
    the database's lead-id order (its collation), never a comparison of ids here."""
    return [r["lead_id"] for r in sorted(rows, key=lambda r: r["sort_key"])]


def promise_marks(su) -> None:
    """Some open promises marked sent or not needed (the fixture clears marks before every test)."""
    su.execute(
        """insert into private.promise_mark (lead_id, promise_key, marked_by, mark)
           select p.lead_id, p.promise_key, %s, case when p.lead_id like '%%1' then 'sent' else 'not_needed' end
           from private.promise p
           where p.state = 'open' and (p.lead_id like 'X-%%5' or p.lead_id like 'X-%%1' or p.lead_id = 'T-A1-002')
           on conflict do nothing""", [uuid.uuid4()])


# ---------------------------------------------------------------------------
# Totals, rows and order against list_leads
# ---------------------------------------------------------------------------

MATRIX = [
    {}, {"buckets": ["dcd", "fu", "int", "ni"]}, {"buckets": []}, {"statuses": ["Synthetic status fu"]},
    {"stages": ["overdue", "due_today", "promise_open", "going_quiet"]}, {"stages": ["waiting", "enrolled"]},
    {"todo": "today"}, {"todo": "promise"}, {"personas": ["P01", "PROV"]}, {"personas": ["INSUF"]},
    {"enrolled": True}, {"enrolled": False, "prior_customer": False}, {"prior_customer": True},
    {"pod": "Pod South"}, {"pod": "Pod Nowhere"}, {"entry_month": "m0"}, {"entry_month": "m1"},
    {"entry_month": "m2"}, {"entry_month": "m3_older"}, {"entry_month": "none"},
    {"entry_from": "2026-10-15", "entry_to": "2026-11-15"}, {"entry_from": "2026-11-20"},
    {"entry_to": "2026-10-02"}, {"entry_month": "m1", "buckets": ["fu", "int"], "todo": "today"},
    {"entry_from": "2026-11-01", "stages": ["followup_due"], "personas": ["P02"]},
]


@pytest.mark.parametrize("filters", MATRIX, ids=[json.dumps(f) for f in MATRIX])
def test_start_total_equals_list_total(su, as_user, world, bulk, filters):
    for key in ROLES:
        su.execute("delete from private.rate_counter")
        api = as_user(key)
        s = start(api, filters)
        assert s["ok"] is True and s["today"] == "2026-12-02" and s["cap"] == 100000 and s["page_size"] == 2000
        assert s["total"] == api.call("list_leads", p_filters=filters, p_size=1)["total"], key
    pa_filter = {"pa": world.person_ids["pa_bulk"]}
    for key in ("mgr_b", "leader", "pa_a1"):
        api = as_user(key)
        assert start(api, pa_filter)["total"] == api.call("list_leads", p_filters=pa_filter, p_size=1)["total"]


@pytest.mark.parametrize("key, filters, sort", [
    ("leader", {}, "priority"),
    ("mgr_b", {"buckets": ["dcd", "fu", "int"]}, "last_call"),
    ("pa_bulk", {"entry_month": "m1"}, "entry_date"),
    ("admin", {"todo": "today"}, "lead_id"),
    # a to-do filter reads the open promises of the whole scope at once, the others lead by lead
    ("leader", {"stages": ["overdue", "due_today", "promise_open", "on_track"]}, "priority"),
    ("pa_a1", {}, "priority"),
    ("mgr_a", {"personas": ["P01", "P02", "PROV"]}, "last_call"),
])
def test_pages_return_exactly_the_list(su, as_user, world, bulk, key, filters, sort):
    promise_marks(su)
    api = as_user(key)
    s, rows, pages = export_all(api, filters, sort)
    listed = list_all(api, filters, sort=sort)
    ids = [r["lead_id"] for r in rows]
    assert ids == sorted(ids)  # lead-id order on the wire
    assert len(ids) == len(set(ids)) == s["total"] == len(listed)
    by_id = {r["lead_id"]: r for r in listed}
    assert set(ids) == set(by_id)
    for row in rows:
        assert {f: row[f] for f in FIELDS} == {f: by_id[row["lead_id"]][f] for f in FIELDS}, row["lead_id"]
    assert pages == max(1, -(-s["total"] // 2000))
    if key == "mgr_b" or (key == "leader" and not filters):
        assert pages >= 2  # really paged
    run = run_row(su, s["export_id"])
    assert run["rows_sent"] == run["planned"] == s["total"] and run["pages"] == pages


def test_promise_dates_and_stages_are_exercised(su, as_user, bulk):
    """The comparison above covers every promise case: due dates in the past, today and later,
    stated and default, marked and kept, and every to-do state."""
    promise_marks(su)
    _s, rows, _n = export_all(as_user("leader"))
    states = {r["todo_state"] for r in rows}
    assert states >= {"overdue", "due_today", "promise_open", "ready_to_enrol", "first_call", "followup_due",
                      "going_quiet", "on_track", "waiting", "not_interested", "enrolled", "other_status"}
    dues = {r["promise_due"] for r in rows if r["promise_due"]}
    assert min(dues) < "2026-12-02" < max(dues) and "2026-12-02" in dues


@pytest.mark.parametrize("sort", SORTS)
def test_export_order_matches_list(as_user, bulk, sort):
    for key, filters in (("leader", {}), ("mgr_b", {"stages": ["going_quiet", "followup_due", "overdue"]})):
        api = as_user(key)
        _s, rows, _n = export_all(api, filters, sort)
        assert ordered(rows) == [r["lead_id"] for r in list_all(api, filters, sort=sort)], (key, sort)


BAD = [
    ([], "filters must be an object"), (Jsonb("x"), "filters must be an object"),
    ({"nope": 1, "zzz": 2}, "unknown key: nope, zzz"), ({"buckets": ["dcd", "xx"]}, "buckets"),
    ({"buckets": "dcd"}, "buckets"), ({"statuses": ["x" * 201]}, "statuses"), ({"stages": ["soon"]}, "stages"),
    ({"todo": "tomorrow"}, "todo"), ({"personas": ["P1"]}, "personas"), ({"enrolled": "yes"}, "enrolled"),
    ({"prior_customer": 1}, "prior_customer"), ({"pa": "12"}, "pa"), ({"pa": -1}, "pa"), ({"pod": 3}, "pod"),
    ({"entry_month": "m4"}, "entry_month"), ({"entry_from": "2026-02-30"}, "entry_from"),
    ({"entry_to": "2101-01-01"}, "entry_to"), ({"entry_from": "2026-11-15", "entry_to": "2026-11-14"}, "entry_range"),
    ({"entry_month": "m1", "entry_to": "2026-11-30"}, "entry_both"),
]


@pytest.mark.parametrize("filters, detail", BAD, ids=[d for _f, d in BAD])
def test_bad_filters_refused_as_list_leads_refuses_them(su, as_user, world, filters, detail):
    api = as_user("mgr_a")
    runs = su.execute("select count(*) from private.export_run").fetchone()[0]
    seen = last_log_id(su)
    mine = expect_error("invalid_filter", api.call, "export_leads_start", p_filters=filters)
    theirs = expect_error("invalid_filter", api.call, "list_leads", p_filters=filters)
    assert (mine.sqlstate, mine.detail) == (theirs.sqlstate, theirs.detail) == ("22023", detail)
    assert su.execute("select count(*) from private.export_run").fetchone()[0] == runs
    assert log_rows(su, world.users["mgr_a"].user_id, seen) == []


@pytest.mark.parametrize("sort", ["", "Priority", "name", "lead_id "])
def test_bad_sort_refused(as_user, sort):
    api = as_user("pa_a1")
    mine = expect_error("invalid_sort", api.call, "export_leads_start", p_sort=sort)
    theirs = expect_error("invalid_sort", api.call, "list_leads", p_sort=sort)
    assert mine.sqlstate == theirs.sqlstate == "22023"


def test_null_filters_and_sort_are_the_defaults(as_user, world):
    api = as_user("pa_a1")
    s = api.call("export_leads_start", p_filters=None, p_sort=None)
    assert s["ok"] and s["total"] == len(world.scope["pa_a1"])


# ---------------------------------------------------------------------------
# Scope and ownership
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", ROLES)
def test_scope_per_role(as_user, world, bulk, key):
    _s, rows, _n = export_all(as_user(key))
    assert {r["lead_id"] for r in rows} == scope_of(world, bulk, key)


def test_lead_start_scope(su, as_user, world):
    api = as_user("pa_a1")
    out = api.call("export_lead_start", p_lead_id="T-A1-002")
    assert set(out) == {"export_id", "today", "generated_at"} and out["today"] == "2026-12-02"
    assert datetime.fromisoformat(out["generated_at"]) == datetime.fromisoformat(CLOCK)
    run = run_row(su, out["export_id"])
    assert (run["kind"], run["lead_id"], run["planned"], run["filters"], run["sort"]) == ("lead", "T-A1-002", 1,
                                                                                          None, None)
    expect_error("not_found", api.call, "export_lead_start", p_lead_id="T-B1-001")  # out of scope
    expect_error("not_found", api.call, "export_lead_start", p_lead_id="T-NOPE-001")  # unknown
    assert expect_error("invalid_argument", api.call, "export_lead_start", p_lead_id="bad id!").detail == "lead_id"
    expect_error("invalid_argument", api.call, "export_lead_start", p_lead_id=None)
    assert as_user("mgr_a").call("export_lead_start", p_lead_id="T-A1-002")["export_id"]
    assert as_user("leader").call("export_lead_start", p_lead_id="T-U-001")["export_id"]
    # a removed lead is out of every scope
    su.execute("update private.lead set removed_at = now() where lead_id = 'T-A1-003'")
    try:
        expect_error("not_found", as_user("leader").call, "export_lead_start", p_lead_id="T-A1-003")
    finally:
        su.execute("update private.lead set removed_at = null where lead_id = 'T-A1-003'")


def test_runs_belong_to_their_user(as_user, world):
    mine = start(as_user("pa_a1"))
    expect_error("not_found", page, as_user("pa_a2"), mine["export_id"])
    expect_error("not_found", page, as_user("leader"), mine["export_id"])
    expect_error("not_found", page, as_user("pa_a1"), uuid.uuid4())
    expect_error("not_found", page, as_user("pa_a1"), None)
    lead_run = as_user("pa_a1").call("export_lead_start", p_lead_id="T-A1-001")
    expect_error("not_found", page, as_user("pa_a1"), lead_run["export_id"])  # not a leads run
    assert len(page(as_user("pa_a1"), mine["export_id"])["rows"]) == len(world.scope["pa_a1"])


# ---------------------------------------------------------------------------
# The run: one forward pass, the repeated page, the end, expiry, access changes mid-run
# ---------------------------------------------------------------------------

def test_out_of_order_after_is_invalid_cursor(as_user, bulk):
    api = as_user("leader")
    s = start(api)
    expect_error("invalid_cursor", page, api, s["export_id"], "T-A1-001")  # the first page has no after
    p1 = page(api, s["export_id"])
    p2 = page(api, s["export_id"], p1["next_after"])
    expect_error("invalid_cursor", page, api, s["export_id"], None)  # two pages back
    expect_error("invalid_cursor", page, api, s["export_id"], p1["rows"][5]["lead_id"])  # inside a page
    expect_error("invalid_cursor", page, api, s["export_id"], "X-09999")  # ahead
    expect_error("invalid_cursor", page, api, s["export_id"], "bad id!")
    expect_error("invalid_cursor", page, api, s["export_id"], "")
    p3 = page(api, s["export_id"], p2["next_after"])
    assert p3["next_after"] is None and p3["sent"] == s["total"]


def test_repeating_the_last_page_returns_it_again_without_counting(su, as_user, bulk):
    api = as_user("mgr_b")
    s = start(api)
    p1 = page(api, s["export_id"])
    again = page(api, s["export_id"])  # the first page's answer was lost
    assert again["rows"] == p1["rows"] and again["repeated"] is True and p1["repeated"] is False
    assert again["next_after"] == p1["next_after"] and again["sent"] == p1["sent"] == 2000
    p2 = page(api, s["export_id"], p1["next_after"])
    run = run_row(su, s["export_id"])
    assert run["rows_sent"] == 4000 and run["pages"] == 2
    again = page(api, s["export_id"], p1["next_after"])
    assert again["rows"] == p2["rows"] and again["next_after"] == p2["next_after"]
    assert run_row(su, s["export_id"])["rows_sent"] == 4000
    p3 = page(api, s["export_id"], p2["next_after"])
    assert p3["next_after"] is None and len(p3["rows"]) == s["total"] - 4000
    again = page(api, s["export_id"], p2["next_after"])  # the last page, again
    assert again["rows"] == p3["rows"] and again["next_after"] is None and again["sent"] == s["total"]
    run = run_row(su, s["export_id"])
    assert (run["rows_sent"], run["pages"], run["planned"]) == (s["total"], 3, s["total"])


def test_a_repeated_page_that_lost_a_lead_does_not_end_the_run(su, as_user, world, bulk):
    """The first page's answer is lost and one of its leads leaves the scope before the repeat: the
    repeat is one lead short, but the run goes on and every remaining lead comes once."""
    api = as_user("mgr_b")
    s = start(api)
    p1 = page(api, s["export_id"])
    gone = p1["rows"][10]["lead_id"]
    su.execute("update private.lead set removed_at = now() where lead_id = %s", [gone])
    try:
        again = page(api, s["export_id"])
        assert again["repeated"] is True and len(again["rows"]) == 1999
        assert gone not in {r["lead_id"] for r in again["rows"]}
        # the count never goes down: the lost answer held the lead that has gone
        assert again["next_after"] == p1["next_after"] and again["sent"] == 2000
        rows, after = list(again["rows"]), again["next_after"]
        while after:
            p = page(api, s["export_id"], after)
            rows.extend(p["rows"])
            after = p["next_after"]
        ids = [r["lead_id"] for r in rows]
        assert len(ids) == len(set(ids)) and set(ids) == scope_of(world, bulk, "mgr_b") - {gone}
        assert p["sent"] == s["total"] == len(ids) + 1 and p["more_exist"] is False
        assert closing_rows(su, s["export_id"]) == []
    finally:
        su.execute("update private.lead set removed_at = null where lead_id = %s", [gone])


def test_leads_that_start_to_match_mid_run_are_sent(su, as_user, world, bulk):
    """A lead that starts to match during the run, after the current position, is in the file: the
    run sends more than it counted at start."""
    api = as_user("mgr_b")
    s = start(api)
    p1 = page(api, s["export_id"])
    su.execute("insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage) "
               "values ('X-99999', %s, %s, 'dcd', 'new')", [world.person_ids["pa_b1"], world.person_ids["mgr_b"]])
    try:
        rows, after = list(p1["rows"]), p1["next_after"]
        while after:
            p = page(api, s["export_id"], after)
            rows.extend(p["rows"])
            after = p["next_after"]
        assert rows[-1]["lead_id"] == "X-99999"
        assert p["sent"] == len(rows) == s["total"] + 1 == p["planned"] + 1 and p["more_exist"] is False
        end = page(api, s["export_id"], "X-99999")
        assert end["rows"] == [] and end["next_after"] is None and end["sent"] == s["total"] + 1
        # the audit: the start row with the count at start, one closing row with what was sent
        assert start_rows(su, s["export_id"]) == [s["total"]]
        assert closing_rows(su, s["export_id"]) == [("finished", s["total"] + 1, s["total"] + 1)]
    finally:
        su.execute("delete from private.lead where lead_id = 'X-99999'")


def closing_rows(su, export_id) -> list[tuple]:
    """(stage, rows_returned, sent) of the closing access-log rows of one run."""
    return [tuple(r) for r in su.execute(
        """select filters ->> 'stage', rows_returned, (filters ->> 'sent')::integer from private.access_log
           where action = 'export' and filters ->> 'export_id' = %s and filters ? 'stage' order by id""",
        [str(export_id)]).fetchall()]


def start_rows(su, export_id) -> list[int]:
    return [r[0] for r in su.execute(
        """select rows_returned from private.access_log
           where action = 'export' and filters ->> 'export_id' = %s and not filters ? 'stage' order by id""",
        [str(export_id)]).fetchall()]


def run_to_end(api, export_id, rows, after) -> dict:
    p = None
    while after:
        p = page(api, export_id, after)
        rows.extend(p["rows"])
        after = p["next_after"]
    return p


def test_finished_with_the_count_at_start_writes_no_closing_row(su, as_user, bulk):
    api = as_user("mgr_b")
    s, rows, _n = export_all(api)
    again = page(api, s["export_id"], run_row(su, s["export_id"])["page_after"])  # the last page, again
    assert again["repeated"] is True and again["sent"] == s["total"] == len(rows)
    assert start_rows(su, s["export_id"]) == [s["total"]] and closing_rows(su, s["export_id"]) == []
    assert run_row(su, s["export_id"])["closed"] is True


def test_finished_above_the_count_writes_one_closing_row(su, as_user, world, bulk):
    """A lead starts to match after the position reached: sent ends one above the start's count,
    one closing row says so, and asking for the last page again writes no second one."""
    api = as_user("mgr_b")
    s = start(api)
    p1 = page(api, s["export_id"])
    su.execute("insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage) "
               "values ('X-99999', %s, %s, 'dcd', 'new')", [world.person_ids["pa_b1"], world.person_ids["mgr_b"]])
    try:
        rows = list(p1["rows"])
        p = run_to_end(api, s["export_id"], rows, p1["next_after"])
        assert p["sent"] == len(rows) == s["total"] + 1
        for _ in range(3):
            assert page(api, s["export_id"], run_row(su, s["export_id"])["page_after"])["repeated"] is True
        page(api, s["export_id"], "X-99999")  # past the end: empty
        assert closing_rows(su, s["export_id"]) == [("finished", s["total"] + 1, s["total"] + 1)]
        row = su.execute("select filters, app_role, lead_id from private.access_log where action = 'export' "
                         "and filters ->> 'stage' = 'finished' and filters ->> 'export_id' = %s",
                         [s["export_id"]]).fetchone()
        assert row == ({"kind": "leads", "export_id": s["export_id"], "stage": "finished", "sent": s["total"] + 1,
                        "planned": s["total"], "cap": 100000, "more_exist": False}, "manager", None)
    finally:
        su.execute("delete from private.lead where lead_id = 'X-99999'")


def test_finished_below_the_count_writes_one_closing_row(su, as_user, world, bulk):
    api = as_user("pa_bulk")
    s = start(api)
    p1 = page(api, s["export_id"])
    gone = [r["lead_id"] for r in p1["rows"]][-1]
    su.execute("update private.lead set removed_at = now() where owner_person_id = %s and lead_id > %s",
               [world.person_ids["pa_bulk"], gone])
    try:
        p = run_to_end(api, s["export_id"], list(p1["rows"]), p1["next_after"])
        assert p["sent"] == 2000 < s["total"]
        assert closing_rows(su, s["export_id"]) == [("finished", 2000, 2000)]
    finally:
        su.execute("update private.lead set removed_at = null where owner_person_id = %s",
                   [world.person_ids["pa_bulk"]])


def test_an_abandoned_run_is_settled_once_it_expires(su, as_user, world, bulk):
    """Cancelled after one page: no closing row while the run could go on; once it has expired, the
    next start (anyone's) writes it, once; a run that sent its count at start gets none."""
    api = as_user("mgr_b")
    s = start(api)
    page(api, s["export_id"])
    whole = start(as_user("pa_a1"))
    page(as_user("pa_a1"), whole["export_id"])  # finished, sent = planned
    lead_run = as_user("pa_a2").call("export_lead_start", p_lead_id="T-A2-001")
    start(as_user("leader"))  # within 30 minutes: nothing to settle yet
    assert closing_rows(su, s["export_id"]) == []
    with clock(su, "2026-12-02T12:30:01+05:30"):
        start(as_user("pa_a2"))
        start(as_user("leader"))
    assert closing_rows(su, s["export_id"]) == [("expired", 2000, 2000)]
    assert closing_rows(su, whole["export_id"]) == [] and closing_rows(su, lead_run["export_id"]) == []
    row = su.execute("select user_id, app_role from private.access_log where filters ->> 'stage' = 'expired' "
                     "and filters ->> 'export_id' = %s", [s["export_id"]]).fetchone()
    assert row == (world.users["mgr_b"].user_id, "manager")
    # pruned two days on, settled before (no second row)
    with clock(su, "2026-12-04T12:01:00+05:30"):
        start(as_user("pa_a2"))
    assert run_row(su, s["export_id"]) is None and closing_rows(su, s["export_id"]) == [("expired", 2000, 2000)]


def test_a_repeat_serves_the_whole_id_range_of_the_lost_page(su, as_user, world, bulk):
    """A lead starts to match inside the first page's id range before the repeat: the repeat holds
    it, the run continues after the same lead, and every matching lead comes exactly once."""
    api = as_user("mgr_b")
    s = start(api)
    p1 = page(api, s["export_id"])
    ids1 = [r["lead_id"] for r in p1["rows"]]
    new = ids1[1000] + "b"  # sorts right after a lead in the middle of the page
    assert ids1[1000] < new < ids1[1001]
    su.execute("insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage) "
               "values (%s, %s, %s, 'dcd', 'new')", [new, world.person_ids["pa_b1"], world.person_ids["mgr_b"]])
    try:
        again = page(api, s["export_id"])
        got = [r["lead_id"] for r in again["rows"]]
        assert again["repeated"] is True and len(got) == 2001 and new in got and got[-1] == ids1[-1]
        assert again["next_after"] == p1["next_after"] and again["sent"] == 2001
        rows = list(again["rows"])
        p = run_to_end(api, s["export_id"], rows, again["next_after"])
        ids = [r["lead_id"] for r in rows]
        assert len(ids) == len(set(ids)) and set(ids) == scope_of(world, bulk, "mgr_b") | {new}
        assert p["sent"] == len(ids) == s["total"] + 1
        assert closing_rows(su, s["export_id"]) == [("finished", s["total"] + 1, s["total"] + 1)]
    finally:
        su.execute("delete from private.lead where lead_id = %s", [new])


def test_a_finished_runs_last_page_again_serves_its_whole_range(su, as_user, world, bulk):
    """The page that finished the run, asked for again after a lead started to match inside its
    range: the repeat holds every lead of the lost answer plus the new one, more_exist stays false
    below the cap, and the count and a closing row say what left."""
    api = as_user("mgr_b")
    s, rows, _n = export_all(api)
    run = run_row(su, s["export_id"])
    last = [r["lead_id"] for r in rows if r["lead_id"] > run["page_after"]]
    new = last[0] + "b"
    assert last[0] < new < last[1]
    su.execute("insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage) "
               "values (%s, %s, %s, 'dcd', 'new')", [new, world.person_ids["pa_b1"], world.person_ids["mgr_b"]])
    try:
        again = page(api, s["export_id"], run["page_after"])
        got = [r["lead_id"] for r in again["rows"]]
        assert again["repeated"] is True and set(got) == set(last) | {new} and len(got) == len(last) + 1
        assert again["more_exist"] is False and again["next_after"] is None
        assert again["sent"] == s["total"] + 1 == run_row(su, s["export_id"])["rows_sent"]
        assert start_rows(su, s["export_id"]) == [s["total"]]
        assert closing_rows(su, s["export_id"]) == [("finished", s["total"] + 1, s["total"] + 1)]
        # the same again: nothing new left, so no further closing row
        again2 = page(api, s["export_id"], run["page_after"])
        assert [r["lead_id"] for r in again2["rows"]] == got and again2["sent"] == s["total"] + 1
        assert closing_rows(su, s["export_id"]) == [("finished", s["total"] + 1, s["total"] + 1)]
        # past the end: empty, finished
        end = page(api, s["export_id"], run["last_lead_id"])
        assert end["rows"] == [] and end["next_after"] is None and end["more_exist"] is False
    finally:
        su.execute("delete from private.lead where lead_id = %s", [new])


def test_a_repeat_that_fills_the_cap_ends_the_run_on_the_next_page(su, as_user, world, bulk):
    """The first page's answer is lost and leads start to match inside its range until the repeat
    holds exactly the cap: the next page has no room, finds the leads still left, ends the run and
    says more leads match (the file is not complete)."""
    api = as_user("pa_bulk")
    total = len(scope_of(world, bulk, "pa_bulk"))
    cap = total + 10
    with flag(su, "export_max_rows", cap):
        s = start(api)
    assert (s["total"], s["cap"]) == (total, cap)
    p1 = page(api, s["export_id"])
    ids1 = [r["lead_id"] for r in p1["rows"]]
    extra = [i + "b" for i in ids1[:cap - 2000]]
    su.execute("insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage) "
               "select x, %s, %s, 'dcd', 'new' from unnest(%s::text[]) as t (x)",
               [world.person_ids["pa_bulk"], world.person_ids["mgr_b"], extra])
    try:
        again = page(api, s["export_id"])
        assert again["repeated"] is True and len(again["rows"]) == cap and again["sent"] == cap
        assert again["next_after"] == p1["next_after"] and again["more_exist"] is False
        p2 = page(api, s["export_id"], again["next_after"])
        assert p2["rows"] == [] and p2["next_after"] is None and p2["more_exist"] is True and p2["sent"] == cap
        run = run_row(su, s["export_id"])
        assert run["done"] is True and run["closed"] is True and run["more_exist"] is True
        assert closing_rows(su, s["export_id"]) == [("finished", cap, cap)]
    finally:
        su.execute("delete from private.lead where lead_id = any (%s)", [extra])


def test_a_page_waiting_while_the_run_is_settled_is_refused(su, as_user, bulk):
    """A page that began just before the 30 minutes were over, served after another start closed the
    run as expired: refused, so nothing leaves that the closing row does not count."""
    api = as_user("mgr_b")
    s = start(api)
    p1 = page(api, s["export_id"])
    with clock(su, "2026-12-02T12:30:01+05:30"):
        start(as_user("leader"))  # settles the run: closed, expired row written
    assert closing_rows(su, s["export_id"]) == [("expired", 2000, 2000)]
    # the page's own clock is still inside the 30 minutes
    err = expect_error("invalid_state", page, api, s["export_id"], p1["next_after"])
    assert (err.sqlstate, err.detail) == ("55000", "export_expired")
    assert run_row(su, s["export_id"])["rows_sent"] == 2000


def test_the_cap_stops_a_run_and_says_more_leads_match(su, as_user, world):
    """Planned at the cap; a lead starts to match: the run stops at the cap and flags the rest."""
    api = as_user("pa_a1")
    with flag(su, "export_max_rows", 5):
        s = start(api)
    assert s["total"] == s["cap"] == 5
    su.execute("insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage) "
               "values ('T-A1-999', %s, %s, 'dcd', 'new')", [world.person_ids["pa_a1"], world.person_ids["mgr_a"]])
    try:
        p1 = page(api, s["export_id"])
        assert len(p1["rows"]) == p1["sent"] == 5 and p1["cap"] == 5
        assert p1["next_after"] is None and p1["more_exist"] is True
        assert "T-A1-999" not in {r["lead_id"] for r in p1["rows"]}
        again = page(api, s["export_id"])  # its answer lost: the same flag
        assert again["rows"] == p1["rows"] and again["more_exist"] is True and again["next_after"] is None
        end = page(api, s["export_id"], p1["rows"][-1]["lead_id"])
        assert end == {"rows": [], "next_after": None, "sent": 5, "planned": 5, "cap": 5, "more_exist": True,
                       "repeated": False}
        run = run_row(su, s["export_id"])
        assert (run["rows_sent"], run["done"], run["more_exist"]) == (5, True, True)
    finally:
        su.execute("delete from private.lead where lead_id = 'T-A1-999'")


def test_a_finished_run_sends_nothing_more(su, as_user, world):
    api = as_user("pa_a1")
    s = start(api)
    p1 = page(api, s["export_id"])
    assert p1["next_after"] is None and len(p1["rows"]) == s["total"] == len(world.scope["pa_a1"])
    su.execute("insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage) "
               "values ('T-A1-999', %s, %s, 'dcd', 'new')", [world.person_ids["pa_a1"], world.person_ids["mgr_a"]])
    try:
        end = page(api, s["export_id"], p1["rows"][-1]["lead_id"])
        assert end == {"rows": [], "next_after": None, "sent": s["total"], "planned": s["total"],
                       "cap": 100000, "more_exist": False, "repeated": False}
        assert run_row(su, s["export_id"])["rows_sent"] == s["total"]
    finally:
        su.execute("delete from private.lead where lead_id = 'T-A1-999'")


def test_a_run_expires_after_30_minutes(su, as_user, bulk):
    api = as_user("leader")
    s = start(api)
    p1 = page(api, s["export_id"])
    with clock(su, "2026-12-02T12:29:59+05:30"):
        p2 = page(api, s["export_id"], p1["next_after"])
    with clock(su, "2026-12-02T12:30:01+05:30"):
        err = expect_error("invalid_state", page, api, s["export_id"], p2["next_after"])
        assert (err.sqlstate, err.detail) == ("55000", "export_expired")
        expect_error("invalid_state", page, api, s["export_id"], p1["next_after"])  # a repeat too


def test_a_user_disabled_mid_run_is_refused(su, as_user, bulk):
    api = as_user("pa_bulk")
    s = start(api)
    p1 = page(api, s["export_id"])
    su.execute("update private.app_user set disabled_by_admin = true, disabled_at = now() "
               "where email = 'pa.bulk@example.test'")
    try:
        err = expect_error("not_authorised", page, api, s["export_id"], p1["next_after"])
        assert err.sqlstate == "42501"
    finally:
        su.execute("update private.app_user set disabled_by_admin = false, disabled_at = null "
                   "where email = 'pa.bulk@example.test'")
    assert page(api, s["export_id"], p1["next_after"])["next_after"] is None


def test_a_manager_who_loses_a_report_gets_none_of_their_leads_after(su, as_user, world, bulk):
    api = as_user("mgr_b")
    s = start(api)
    p1 = page(api, s["export_id"])
    owners = {r["owner_name"] for r in p1["rows"]}
    assert {"Fixture Advisor B1", "Fixture Advisor Bulk"} <= owners
    # the team changes: the bulk advisor's leads now carry another manager
    su.execute("update private.lead set manager_person_id = %s where owner_person_id = %s",
               [world.person_ids["mgr_a"], world.person_ids["pa_bulk"]])
    try:
        rows, after = [], p1["next_after"]
        while after:
            p = page(api, s["export_id"], after)
            rows.extend(p["rows"])
            after = p["next_after"]
        assert rows and {r["owner_name"] for r in rows} == {"Fixture Advisor B1"}
        run = run_row(su, s["export_id"])
        assert run["rows_sent"] == 2000 + len(rows) < run["planned"] == s["total"]
        assert p["sent"] == run["rows_sent"]
    finally:
        su.execute("update private.lead set manager_person_id = %s where owner_person_id = %s",
                   [world.person_ids["mgr_b"], world.person_ids["pa_bulk"]])


def test_month_and_stage_are_pinned_across_midnight_on_the_1st(su, as_user, world, bulk):
    """A run started at 23:59 IST on 30 November with M0 keeps November (and its stages) on pages
    served after midnight; a new run then uses December."""
    api = as_user("leader")
    with clock(su, "2026-11-30T23:59:00+05:30"):
        s = start(api, {"entry_month": "m0"})
        listed = list_all(api, {"entry_month": "m0"})
    assert s["today"] == "2026-11-30"
    rows, after = [], None
    with clock(su, "2026-12-01T00:01:00+05:30"):
        for _ in range(10):
            p = page(api, s["export_id"], after)
            rows.extend(p["rows"])
            after = p["next_after"]
            if after is None:
                break
        fresh = start(api, {"entry_month": "m0"})
        now_listed = api.call("list_leads", p_filters={"entry_month": "m0"}, p_size=1)["total"]
    by_id = {r["lead_id"]: r for r in listed}
    assert [r["lead_id"] for r in rows] == sorted(by_id)
    for row in rows:
        assert {f: row[f] for f in FIELDS} == {f: by_id[row["lead_id"]][f] for f in FIELDS}, row["lead_id"]
    assert min(r["entry_date"] for r in rows) >= "2026-11-01"
    assert any(r["entry_date"] < "2026-12-01" for r in rows)
    assert fresh["today"] == "2026-12-01" and fresh["total"] == now_listed < s["total"]


# ---------------------------------------------------------------------------
# Cap, audit, flags, rate, prune
# ---------------------------------------------------------------------------

def test_cap_refuses_without_a_run_or_a_log_row(su, as_user, world):
    user = world.users["mgr_a"]
    seen = last_log_id(su)
    with flag(su, "export_max_rows", 5):
        assert len(world.scope["mgr_a"]) > 5
        out = start(as_user("mgr_a"))
        assert out == {"ok": False, "reason": "too_many_rows", "total": len(world.scope["mgr_a"]), "cap": 5,
                       "today": "2026-12-02"}
        assert su.execute("select count(*) from private.export_run where user_id = %s",
                          [user.user_id]).fetchone()[0] == 0
        assert log_rows(su, user.user_id, seen) == []
        # the refused start still counted against the hour
        assert su.execute("select sum(n) from private.rate_counter where user_id = %s and action = 'export'",
                          [user.user_id]).fetchone()[0] == 1
        # exactly the cap is allowed
        assert len(world.scope["pa_a1"]) == 5 and start(as_user("pa_a1"))["ok"] is True
    for bad in ("many", -1, 1.5, None):
        with flag(su, "export_max_rows", bad):
            assert start(as_user("pa_a1"))["cap"] == 100000


def test_one_export_log_row_per_start_and_none_per_page(su, as_user, world, bulk):
    user = world.users["leader"]
    seen = last_log_id(su)
    filters = {"buckets": ["dcd", "fu"], "entry_month": "m2"}
    s, rows, pages = export_all(as_user("leader"), filters, "last_call")
    assert pages >= 1
    logged = log_rows(su, user.user_id, seen)
    assert logged == [("export", None, {"kind": "leads", "export_id": s["export_id"], "filters": filters,
                                         "sort": "last_call", "today": "2026-12-02", "total": s["total"],
                                         "cap": 100000}, s["total"])]
    role = su.execute("select app_role from private.access_log where user_id = %s and id > %s",
                      [user.user_id, seen]).fetchone()[0]
    assert role == "leadership"


def test_the_lead_export_row_is_never_swallowed(su, as_user, world):
    """One export row per lead export, even twice on the same lead and day and next to the lead
    page's own reads (open_lead, lead_activity), which are logged as always."""
    user = world.users["pa_a1"]
    api = as_user("pa_a1")
    seen = last_log_id(su)
    first = api.call("export_lead_start", p_lead_id="T-A1-001")
    api.call("open_lead", p_lead_id="T-A1-001")
    api.call("lead_activity", p_lead_id="T-A1-001")
    second = api.call("export_lead_start", p_lead_id="T-A1-001")
    logged = log_rows(su, user.user_id, seen)
    assert [(a, lead) for a, lead, _f, _n in logged] == [
        ("export", "T-A1-001"), ("open_lead", "T-A1-001"), ("lead_activity", "T-A1-001"), ("export", "T-A1-001")]
    assert logged[0][2:] == ({"kind": "lead", "export_id": first["export_id"]}, 1)
    assert logged[3][2:] == ({"kind": "lead", "export_id": second["export_id"]}, 1)
    assert first["export_id"] != second["export_id"]


def test_export_roles_flag(su, as_user, world):
    pa = as_user("pa_a1")
    s = start(pa)
    with flag(su, "export_roles", ["manager", "leadership", "admin"]):
        for call in (lambda: start(pa), lambda: pa.call("export_lead_start", p_lead_id="T-A1-001"),
                     lambda: page(pa, s["export_id"])):
            assert expect_error("not_authorised", call).sqlstate == "42501"
        assert start(as_user("mgr_a"))["ok"] is True
    for off in ([], None, "pa", {"pa": True}):
        with flag(su, "export_roles", off):
            for key in ("pa_a1", "mgr_a", "leader", "admin"):
                expect_error("not_authorised", start, as_user(key))
                expect_error("not_authorised", as_user(key).call, "export_lead_start", p_lead_id="T-A1-001")
    assert len(page(pa, s["export_id"])["rows"]) == len(world.scope["pa_a1"])  # on again: the run goes on


def test_the_21st_start_in_an_hour_is_rate_limited(su, as_user, world):
    user = world.users["pa_a2"]
    api = as_user("pa_a2")
    for n in range(20):
        if n % 2:
            assert start(api)["ok"] is True
        else:
            assert api.call("export_lead_start", p_lead_id="T-A2-001")["export_id"]
    err = expect_error("rate_limited", start, api)
    assert err.sqlstate == "PT429"
    expect_error("rate_limited", api.call, "export_lead_start", p_lead_id="T-A2-001")
    expect_error("rate_limited", start, api, {"nope": 1})  # counted before the filters are read
    assert su.execute("select sum(n) from private.rate_counter where user_id = %s and action = 'export'",
                      [user.user_id]).fetchone()[0] == 20
    assert as_user("pa_a1").call("export_leads_start")["ok"] is True  # per user


def test_pages_count_against_the_list_limit(su, as_user, world):
    user = world.users["pa_a1"]
    api = as_user("pa_a1")
    s = start(api)
    su.execute("insert into private.rate_counter (user_id, action, minute, n) "
               "values (%s, 'list', date_trunc('minute', now()), 600)", [user.user_id])
    assert expect_error("rate_limited", page, api, s["export_id"]).sqlstate == "PT429"
    assert run_row(su, s["export_id"])["pages"] == 0


def test_old_runs_are_pruned_at_start(su, as_user, world):
    me, other = world.users["pa_a1"].user_id, world.users["pa_a2"].user_id
    su.execute("delete from private.export_run")
    for user_id, at in ((me, "2026-11-30T11:59:00+05:30"), (me, "2026-11-30T12:01:00+05:30"),
                        (other, "2026-11-20T12:00:00+05:30")):
        su.execute("insert into private.export_run (user_id, app_role, kind, lead_id, today, planned, cap, "
                   "started_at) values (%s, 'pa', 'lead', 'T-A1-001', '2026-11-30', 1, 1, %s)", [user_id, at])
    as_user("pa_a1").call("export_lead_start", p_lead_id="T-A1-001")
    # every run older than 2 days goes, another user's too
    kept = su.execute("select user_id, started_at from private.export_run order by started_at").fetchall()
    assert [(u, t.astimezone(IST).isoformat()) for u, t in kept] == [
        (me, "2026-11-30T12:01:00+05:30"), (me, "2026-12-02T12:00:00+05:30")]
    start(as_user("pa_a1"))  # the leads start prunes too
    with clock(su, "2026-12-04T12:01:00+05:30"):
        start(as_user("pa_a1"))
    assert su.execute("select count(*) from private.export_run where user_id = %s", [me]).fetchone()[0] == 1


def test_run_table_is_private(su):
    rls = su.execute("select relrowsecurity from pg_class where oid = 'private.export_run'::regclass").fetchone()[0]
    assert rls
    for role in ("anon", "authenticated", "service_role"):
        assert not su.execute("select has_table_privilege(%s, 'private.export_run', 'select')", [role]).fetchone()[0]
    idx = su.execute("select indexdef from pg_indexes where schemaname = 'private' and tablename = 'export_run' "
                     "and indexname = 'export_run_started_idx'").fetchone()[0]
    assert "(started_at)" in idx


# ---------------------------------------------------------------------------
# Order under a collation that is not C
# ---------------------------------------------------------------------------

# Ids whose order differs between plain code-point comparison and a language collation (case,
# "-" and "_").
ICU_IDS = ["A-2", "A_1", "Ab", "aB", "B1", "a-1", "a1", "x-y", "x_y", "Z_0", "z-0", "m-m", "m_M", "M-m"]


@pytest.fixture(scope="module")
def icu_db(server):
    """A throwaway database whose default collation is ICU en-US, with every migration, the fixture
    world and leads with the ids above; dropped after the module."""
    name = f"hub_test_{os.getpid()}_icu"
    with psycopg.connect(server, autocommit=True) as conn:
        conn.execute(f'drop database if exists "{name}" with (force)')
        try:
            conn.execute(f"create database \"{name}\" template template0 encoding 'UTF8' "
                         "locale_provider icu icu_locale 'en-US'")
        except psycopg.Error as exc:
            pytest.skip(f"the test server cannot create an ICU database: {exc}")
    url = pgtest._with_dbname(server, name)
    try:
        pgtest.bootstrap(url)
        pgtest.migrate_up(url)
        with psycopg.connect(url, autocommit=True) as su:
            with su.transaction():
                world = build_world(su)
            su.execute("update private.rate_limit set per_hour = 1000000")
            for i, lead in enumerate(ICU_IDS):
                su.execute(
                    """insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage,
                           n_attempts, last_attempt_at)
                       values (%s, %s, %s, %s, 'followup', 1, timestamptz '2026-11-20 10:00+05:30')""",
                    [lead, world.person_ids["pa_a1"], world.person_ids["mgr_a"], ("dcd", "fu")[i % 2]])
        yield url, world
    finally:
        pgtest.drop_database(server, name)


@pytest.mark.parametrize("sort", SORTS)
def test_order_matches_list_under_a_language_collation(icu_db, sort):
    url, world = icu_db
    with psycopg.connect(url, autocommit=True) as conn:
        provider = conn.execute("select datlocprovider from pg_database where datname = current_database()"
                                ).fetchone()[0]
        assert provider == "i"
        for key in ("leader", "mgr_a"):
            api = Api(conn, world.users[key])
            _s, rows, _n = export_all(api, {}, sort)
            want = [r["lead_id"] for r in list_all(api, {}, sort=sort)]
            assert ordered(rows) == want, (key, sort)
            if sort == "lead_id":
                # the test means something: code-point order of the ids is not the database's
                assert [r["lead_id"] for r in sorted(rows, key=lambda r: (r["sort_key"], r["lead_id"]))] != want
