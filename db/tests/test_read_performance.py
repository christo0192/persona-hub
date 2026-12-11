"""20261204000900_read_performance changes how some reads are computed, never what they return.

Proof in three parts:
  * the rewritten calendar helper gives the same dates and the same errors as the original text
    (taken from 20261202000300 and loaded as a temporary function next to it) over a wide grid
    of days and n, with holidays, working Saturdays, days missing from the calendar, n = 0,
    large n and the error cases;
  * private.open_promise_due() gives the same counts and dates as the expression it replaces;
  * on one database, every read the app makes is called for every role with the old function
    texts, then the migration is applied and the same reads are called again: the JSON must be
    identical. Lists are walked to the last page in every sort and a spread of filters, and
    recent calls page by page, with many calls sharing one start time so ties in the sort key
    fall on page boundaries. This runs on data from the load-test generator and on the dev seed.

The same before-and-after snapshot also checks 20261218002500_formatted_date_filter on the dev
seed: with no date filter every read is identical, apart from the two keys it adds to
lead_filter_options. And 20261220002700_home_dcd on generated data: every read is identical apart
from the dcd count it adds to the by_owner and by_pod rows of home_breakdown.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import date, datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

import pgtest
from helpers import IST, ROOT

sys.path.insert(0, str(ROOT / "tools" / "loadtest"))
sys.path.insert(0, str(ROOT / "db" / "seed"))

import loadbench  # noqa: E402
import loadgen  # noqa: E402

import seed  # noqa: E402

PERF = "20261204000900_read_performance.sql"
CORE = ROOT / "supabase" / "migrations" / "20261202000300_core_functions.sql"
TODAY = date(2026, 12, 2)
# Outputs that legitimately change between two snapshots: the clock, and the log the calls write.
SKIP = {"data_freshness", "admin_access_log", "admin_ops_status"}
SORTS = ("priority", "last_call", "entry_date", "lead_id")
FILTERS = ({}, {"buckets": ["dcd", "fu", "int", "ni"]}, {"todo": "today"}, {"todo": "promise"},
           {"stages": ["overdue", "due_today", "promise_open", "going_quiet"]}, {"personas": ["P01", "PROV"]},
           {"enrolled": False, "prior_customer": False})


# ---------------------------------------------------------------------------
# The calendar helper, old and new side by side
# ---------------------------------------------------------------------------

def load_old_add_working_days(conn: psycopg.Connection) -> None:
    text = CORE.read_text(encoding="utf-8")
    start = text.index("create function private.add_working_days(")
    end = text.index("\n$$;\n", start) + len("\n$$;\n")
    conn.execute(text[start:end].replace("create function private.add_working_days(",
                                         "create function pg_temp.awd_old(", 1))


def compare_grid(conn: psycopg.Connection, days: list[date], ns: list[int]) -> int:
    rows = conn.execute(
        """select d, n, private.add_working_days(d, n) is not distinct from pg_temp.awd_old(d, n)
           from unnest(%s::date[]) as d cross join unnest(%s::int[]) as n""",
        [days, ns]).fetchall()
    bad = [(d, n) for d, n, same in rows if not same]
    assert not bad, f"different dates for {bad[:10]}"
    return len(rows)


def outcome(conn: psycopg.Connection, fn: str, day, n):
    try:
        with conn.transaction():
            return ("ok", conn.execute(f"select {fn}(%s::date, %s::int)", [day, n]).fetchone()[0])
    except psycopg.Error as exc:
        return ("error", exc.sqlstate, exc.diag.message_primary, exc.diag.message_detail)


def span(first: date, days: int) -> list[date]:
    return [first + timedelta(days=i) for i in range(days)]


def test_add_working_days_matches_the_original(su):
    with su.transaction(force_rollback=True):
        load_old_add_working_days(su)
        # before the calendar starts, inside it, and past its end (days missing from the table)
        days = span(date(2023, 10, 1), 150) + span(date(2026, 1, 1), 400) + span(date(2030, 9, 1), 200)
        checked = compare_grid(su, days, [0, 1, 2, 3, 5, 10])
        checked += compare_grid(su, days[::7], [30, 100, 250, 366])
        # holidays, working Saturdays and a gap in the calendar
        su.execute("update private.work_calendar set is_working_day = false "
                   "where day in ('2026-12-03', '2026-12-04', '2026-12-25', '2027-01-01', '2026-05-01', '2026-08-14')")
        su.execute("update private.work_calendar set is_working_day = true "
                   "where day in ('2026-12-05', '2026-11-28', '2026-06-13', '2026-12-06')")
        su.execute("delete from private.work_calendar where day between '2026-07-01' and '2026-07-20'")
        middle = span(date(2026, 1, 1), 400)
        checked += compare_grid(su, middle, [0, 1, 2, 3, 5, 30])
        checked += compare_grid(su, middle[::11], [200, 366])
        assert checked > 7000

        # the error cases and nulls give the same outcome
        su.execute("update private.work_calendar set is_working_day = false "
                   "where day between '2027-03-01' and '2027-08-31'")
        for day, n in (("2027-03-01", 2), ("2027-03-10", 1), ("2027-03-01", 0), ("2026-12-02", -1),
                       ("2026-12-02", 367), (None, 2), ("2026-12-02", None)):
            new, old = outcome(su, "private.add_working_days", day, n), outcome(su, "pg_temp.awd_old", day, n)
            assert new == old, (day, n, new, old)
        assert outcome(su, "private.add_working_days", "2027-03-01", 2)[2] == "calendar_exhausted"


def test_open_promise_due_matches_the_old_expression(su, world):
    with su.transaction(force_rollback=True):
        load_old_add_working_days(su)
        leads = sorted(world.open_promise)
        for i in range(40):
            made = TODAY - timedelta(days=i)
            su.execute(
                """insert into private.promise (lead_id, promise_key, made_by, what, made_on, due_on, due_source, state)
                   values (%s, %s, 'advisor', 'Fixture extra promise', %s, %s, %s, %s)""",
                [leads[i % 4], f"pk-extra-{i}", made, made + timedelta(days=4) if i % 4 == 0 else None,
                 "stated" if i % 4 == 0 else "default_2_working_days", "open" if i % 5 else "kept_in_call"])
        su.execute("insert into private.promise_mark (lead_id, promise_key, marked_by, mark) "
                   "values (%s, 'pk-extra-1', %s, 'sent')", [leads[1], uuid.uuid4()])
        su.execute("update private.work_calendar set is_working_day = false where day = %s",
                   [TODAY - timedelta(days=6)])
        old = su.execute(
            """select p.lead_id, min(coalesce(p.due_on, pg_temp.awd_old(p.made_on, 2))), count(*)
               from private.promise p
               where p.state = 'open' and not exists (
                 select 1 from private.promise_mark m where m.lead_id = p.lead_id and m.promise_key = p.promise_key)
               group by p.lead_id order by 1""").fetchall()
        new = su.execute("select lead_id, due, n from private.open_promise_due() order by 1").fetchall()
        assert new == old and len(old) > 5


# ---------------------------------------------------------------------------
# Every read, old text then new text, on the same database
# ---------------------------------------------------------------------------

def walk(conn, actor, fn: str, args: dict) -> list:
    pages, cursor = [], None
    for _ in range(2000):
        _t, page = loadbench.call(conn, actor, fn, {**args, "p_cursor": cursor})
        pages.append(page)
        cursor = page["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError("pagination did not end")


def snapshot(url: str, meta: dict) -> dict:
    out: dict = {}
    with psycopg.connect(url, autocommit=True) as conn:
        actors = loadbench.pick_actors(conn)
        for role in loadbench.ROLES:
            actor = actors[role]
            cases = loadbench.cases_for(conn, actor, meta)
            cases += loadbench.add_followups(conn, actor, cases, depth=3)
            for case in cases:
                if case.fn not in SKIP:
                    out[f"{role} {case.name}"] = loadbench.call(conn, actor, case.fn, case.args)[1]
            for sort in SORTS:
                for filters in FILTERS:
                    out[f"{role} list pages {sort} {json.dumps(filters)}"] = walk(
                        conn, actor, "list_leads", {"p_filters": filters, "p_sort": sort, "p_size": 40})
            out[f"{role} recent_calls pages"] = walk(conn, actor, "recent_calls", {})
            if role == "leadership":
                pod = conn.execute("select min(pod) from private.lead where pod is not null").fetchone()[0]
                out["leadership lead_filter_options pod"] = loadbench.call(
                    conn, actor, "lead_filter_options", {"p_pod": pod})[1]
    return out


def add_ties(conn: psycopg.Connection) -> None:
    """Many calls with one start time on the leads of a small scope and of everyone, so pages of 50
    end in the middle of a tie (broken by call_id)."""
    tie = datetime(2026, 12, 1, 15, 0, tzinfo=IST)
    manager = loadbench.pick_actors(conn)["manager"].person_id
    rows = conn.execute(
        """(select l.lead_id, l.owner_person_id from private.lead l
            where l.manager_person_id = %s order by l.lead_id limit 70)
           union all
           (select l.lead_id, l.owner_person_id from private.lead l order by l.lead_id desc limit 60)""",
        [manager]).fetchall()
    for k, (lead_id, owner) in enumerate(rows):
        for j in range(2):
            conn.execute(
                """insert into private.call (call_id, lead_id, pa_person_id, started_at, duration_ms, connected,
                                             analysis_state, call_no)
                   values (%s, %s, %s, %s, 60000, true, 'logged', 99) on conflict do nothing""",
                [f"TIE-{k:03d}-{j}", lead_id, owner, tie])


def before_after(server: str, name: str, fill, migration: str = PERF) -> tuple[dict, dict]:
    """Every read before and after one migration, on one database migrated up to just before it."""
    files = pgtest.migration_files()
    perf = [p for p in files if p.name == migration]
    assert perf, f"{migration} is missing"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        pgtest.apply_files(url, [p for p in files if p.name < migration])
        meta = fill(url)
        with psycopg.connect(url) as conn:
            add_ties(conn)
            # holidays and a working Saturday among the days promises were made
            conn.execute("update private.work_calendar set is_working_day = false "
                         "where day in ('2026-11-26', '2026-11-27', '2026-12-01', '2026-11-11')")
            conn.execute("update private.work_calendar set is_working_day = true where day = '2026-11-21'")
            conn.execute("delete from private.work_calendar where day between '2026-10-05' and '2026-10-09'")
            conn.execute("update private.rate_limit set per_hour = 1000000")
            conn.commit()
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("vacuum analyze")
        before = snapshot(url, meta)
        pgtest.apply_files(url, perf)
        after = snapshot(url, meta)
        return before, after
    finally:
        pgtest.drop_database(server, name)


def fill_generated(url: str) -> dict:
    p = loadgen.Params(leads=900, today=TODAY, heads=1, managers=3, advisors=12, exited=10, leaders=1, admins=1,
                       pods=3, matched_owners=15, unmatched_owners=6, unmatched_share=0.2,
                       bucket_shares="dcd=0.2,fu=0.15,int=0.15,ni=0.35,other=0.15", analysed_share=0.5,
                       promises_per_analysed=2.5, promise_open_share=0.6, promise_marked_share=0.15,
                       stat_days=3, access_log_days=2, access_log_per_user_day=3, rate_counter_days=1,
                       vocabulary=300, sentences=400, personas=4)
    with psycopg.connect(url) as conn:
        loadgen.fill(conn, p, log=lambda _m: None)
        conn.commit()
        return dict(conn.execute("select key, value from loadtest.meta").fetchall())


def fill_seed(url: str) -> dict:
    seed.main(["--database-url", url, "--leads", "500", "--seed", "11", "--set-domain"])
    with psycopg.connect(url) as conn:
        conn.execute("insert into private.app_flag (name, value) values ('clock_override', %s) "
                     "on conflict (name) do update set value = excluded.value", [Jsonb("2026-12-02T12:00:00+05:30")])
        conn.execute(
            """insert into private.app_user (user_id, email, person_id, app_role, is_active)
               select md5('seed-user/' || x.email)::uuid, x.email, x.person_id, 'pa', true
               from (select email, person_id from private.person where is_active
                     union all select email, null from private.leadership_allowlist
                     union all select email, null from private.admin_email) as x
               on conflict do nothing""")
        conn.commit()
    return {"common_word": "synthetic", "rare_word": "weekend"}


@pytest.fixture(scope="module")
def generated(server):
    return before_after(server, f"hub_test_{os.getpid()}_perf_gen", fill_generated)


@pytest.fixture(scope="module")
def seeded(server):
    return before_after(server, f"hub_test_{os.getpid()}_perf_seed", fill_seed)


def assert_same(before: dict, after: dict) -> None:
    assert before.keys() == after.keys()
    different = [k for k in before if before[k] != after[k]]
    assert not different, f"{len(different)} reads changed, for example {different[:5]}"


def rows_walked(snap: dict, marker: str) -> int:
    return sum(len(page["rows"]) for k, pages in snap.items() if marker in k for page in pages)


def test_every_read_is_the_same_on_generated_data(generated):
    before, after = generated
    assert_same(before, after)
    assert len(before) > 200
    assert rows_walked(before, " list pages ") > 10_000
    assert rows_walked(before, " recent_calls pages") > 1_000


def test_every_read_is_the_same_on_the_seed(seeded):
    before, after = seeded
    assert_same(before, after)
    assert len(before) > 200
    assert rows_walked(before, " list pages ") > 5_000


# 20261218002500_formatted_date_filter: without a date filter every read is the same as before; the
# only change is the two new keys of lead_filter_options.
FORMATTED = "20261218002500_formatted_date_filter.sql"
NEW_OPTION_KEYS = {"entry_months", "entry_dates"}


@pytest.fixture(scope="module")
def seeded_formatted(server):
    return before_after(server, f"hub_test_{os.getpid()}_perf_fdate", fill_seed, FORMATTED)


def test_formatted_date_changes_no_read_on_the_seed(seeded_formatted):
    before, after = seeded_formatted
    options = [k for k in after if "lead_filter_options" in k]
    assert len(options) >= 6
    for k in options:
        assert set(after[k]) - set(before[k]) == NEW_OPTION_KEYS, k
        assert sum(m["leads"] for m in after[k]["entry_months"]) == after[k]["total"], k
        after = {**after, k: {f: v for f, v in after[k].items() if f not in NEW_OPTION_KEYS}}
    assert_same(before, after)
    assert len(before) > 200
    assert rows_walked(before, " list pages ") > 5_000


# 20261220002700_home_dcd: every read is the same as before, apart from the dcd count it adds to each
# by_owner and by_pod row of home_breakdown (generated data: unmatched owners, several pods).
HOME_DCD = "20261220002700_home_dcd.sql"


@pytest.fixture(scope="module")
def generated_home_dcd(server):
    return before_after(server, f"hub_test_{os.getpid()}_perf_dcd", fill_generated, HOME_DCD)


def test_home_dcd_changes_no_read_but_the_new_count(generated_home_dcd):
    before, after = generated_home_dcd
    homes = [k for k in after if k.endswith(" home_breakdown")]
    assert len(homes) == len(loadbench.ROLES)
    tables = counted = 0
    for k in homes:
        stripped = dict(after[k])
        for table in ("by_owner", "by_pod"):
            if after[k][table] is None:
                assert before[k][table] is None, k
                continue
            tables += 1
            for row_before, row_after in zip(before[k][table], after[k][table], strict=True):
                assert set(row_after) - set(row_before) == {"dcd"}, k
                assert 0 <= row_after["dcd"] <= row_after["my_leads"], k
                counted += row_after["dcd"]
            stripped[table] = [{f: v for f, v in r.items() if f != "dcd"} for r in after[k][table]]
            role = k.removesuffix(" home_breakdown")
            assert sum(r["dcd"] for r in after[k][table]) == after[f"{role} home_counts"]["by_bucket"]["dcd"], k
        after = {**after, k: stripped}
    assert tables >= 5 and counted > 0
    assert_same(before, after)
    assert len(before) > 200


@pytest.mark.parametrize("role", ["leadership", "manager"])
def test_ties_fall_on_page_boundaries(generated, role):
    before, _after = generated
    pages = before[f"{role} recent_calls pages"]
    for first, second in zip(pages, pages[1:], strict=False):
        if first["rows"] and second["rows"]:
            last, next_first = first["rows"][-1], second["rows"][0]
            if last["started_at"] == next_first["started_at"] and last["call_id"].startswith("TIE-"):
                return
    raise AssertionError("no page boundary inside the tied start times")
