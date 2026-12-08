"""Every dialled call on the lead page (migration 20261212001900_lead_dials): the packed dials
table, what api.open_lead sends as `dials` (merged with the stored calls, newest first, hidden
until the dials are loaded, from the kept-from date on, at most 400), the day entries of the
Activity tab and their paging, who may run or read what, and the down file. Every row here is
invented."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from helpers import IST, ROOT, expect_error

MIGRATION = "20261212001900_lead_dials.sql"
UP = ROOT / "supabase" / "migrations" / MIGRATION
DOWN = ROOT / "supabase" / "migrations_down" / MIGRATION
LEAD = "T-A1-002"  # pa_a1's lead; stored calls 1 and 2 on 3 and 4 Nov at 10:02 IST, by pa_a1
BULK = "T-BULK-001"  # pa_bulk's lead: no stored call, no activity
CALL1 = datetime(2026, 11, 3, 10, 2, tzinfo=IST)
CALL2 = datetime(2026, 11, 4, 10, 2, tzinfo=IST)
API_ROLES = ("anon", "authenticated", "service_role")

STATE = """insert into private.sync_state (lane, source, detail) values ('facts', 'dials', %s)
           on conflict (lane, source) do update set detail = excluded.detail"""
PACKED = """insert into private.lead_dial (lead_id, first_at, last_at, dialled_at, duration_ms, pa_person_ids)
            values (%s, %s, %s, %s::timestamptz[], %s::integer[], %s::integer[])"""


def state(loaded: bool = True, kept_from: datetime | None = datetime(2026, 6, 8, tzinfo=IST)):
    detail = {"loaded": loaded, "keep_days": 183}
    if kept_from is not None:
        detail["kept_from"] = kept_from.isoformat()
    return STATE, [Jsonb(detail)]


def packed(lead: str, dials: list[tuple[datetime, int | None, int | None]]):
    """One packed row: dials as (time, duration ms, advisor person id), stored oldest first."""
    rows = sorted(dials, key=lambda d: (d[0], -1 if d[1] is None else d[1], -1 if d[2] is None else d[2]))
    return PACKED, [lead, rows[0][0], rows[-1][0], [r[0] for r in rows], [r[1] for r in rows],
                    [r[2] for r in rows]]  # fmt: skip


def dials_of(as_user, key, lead, *setup):
    return as_user(key).call("open_lead", rollback=True, setup=list(setup), p_lead_id=lead)["dials"]


@pytest.fixture
def clean(su):
    """Dials, the dials state and any extra activity written by a test are gone afterwards."""
    yield su
    su.execute("delete from private.lead_dial")
    su.execute("delete from private.sync_state where lane = 'facts' and source in ('dials', 'dials_load')")
    su.execute("delete from private.activity_event where source_id like 'DX-%'")


# ---------------------------------------------------------------------------
# api.open_lead: the merged list
# ---------------------------------------------------------------------------


def test_open_lead_dials_merged_newest_first(as_user, world):
    a1 = world.person_ids["pa_a1"]
    d = dials_of(as_user, "pa_a1", LEAD, state(), packed(LEAD, [
        (datetime(2026, 11, 3, 9, 0, tzinfo=IST), 20_000, a1),
        (CALL2, 0, a1),
        (datetime(2026, 11, 5, 8, 0, tzinfo=IST), None, a1),
    ]))  # fmt: skip
    assert d["complete"] is True and d["kept_from"] == "2026-06-08" and d["listed"] == 5
    assert [r["kind"] for r in d["rows"]] == ["attempt", "call", "attempt", "call", "attempt"]
    assert [r["call_no"] for r in d["rows"]] == [None, 2, None, 1, None]
    times = [datetime.fromisoformat(r["started_at"]) for r in d["rows"]]
    assert times == sorted(times, reverse=True)
    newest, call2, tie = d["rows"][0], d["rows"][1], d["rows"][2]
    assert newest == {"kind": "attempt", "call_id": None, "call_no": None, "started_at": newest["started_at"],
                      "duration_ms": None, "connected": False, "pa_person_id": a1, "pa_name": "Fixture Advisor A1",
                      "analysis_state": None}  # fmt: skip
    assert (call2["call_id"], call2["connected"], call2["duration_ms"], call2["analysis_state"]) == (
        f"C-{LEAD}-2", True, 420000, "logged")
    assert tie["duration_ms"] == 0
    # the latest 20 stored calls stay as they were
    page = as_user("pa_a1").call("open_lead", rollback=True, setup=[state()], p_lead_id=LEAD)
    assert [c["call_no"] for c in page["calls"]] == [2, 1]


def test_open_lead_dials_tie_order_call_before_dial(as_user, world):
    a1 = world.person_ids["pa_a1"]
    d = dials_of(as_user, "pa_a1", LEAD, state(), packed(LEAD, [(CALL2, 5_000, a1), (CALL2, 9_000, a1)]))
    at_tie = [r for r in d["rows"] if datetime.fromisoformat(r["started_at"]) == CALL2]
    assert [r["kind"] for r in at_tie] == ["call", "attempt", "attempt"]
    # two dials at the same instant: the later place in the array first
    assert [r["duration_ms"] for r in at_tie[1:]] == [9_000, 5_000]


def test_open_lead_dials_hidden_until_loaded(as_user, world):
    a1 = world.person_ids["pa_a1"]
    dial = packed(LEAD, [(datetime(2026, 11, 5, 8, 0, tzinfo=IST), 1_000, a1)])
    for setup in ([dial], [state(loaded=False), dial], [state(kept_from=None), dial]):
        d = dials_of(as_user, "pa_a1", LEAD, *setup)
        assert d["complete"] is False
        assert [r["kind"] for r in d["rows"]] == ["call", "call"] and d["listed"] == 2
    assert dials_of(as_user, "pa_a1", LEAD)["kept_from"] is None
    assert dials_of(as_user, "pa_a1", LEAD, state(loaded=False))["kept_from"] is None


def test_open_lead_dials_filtered_by_kept_from(as_user, world):
    a1 = world.person_ids["pa_a1"]
    d = dials_of(as_user, "pa_a1", LEAD, state(kept_from=datetime(2026, 11, 4, tzinfo=IST)), packed(LEAD, [
        (datetime(2026, 11, 3, 9, 0, tzinfo=IST), 1_000, a1),
        (datetime(2026, 11, 4, 9, 0, tzinfo=IST), 2_000, a1),
    ]))  # fmt: skip
    assert d["kept_from"] == "2026-11-04"
    # the older dial is not listed; the older stored call still is (it is real)
    assert [(r["kind"], r["duration_ms"]) for r in d["rows"]] == [
        ("call", 420000), ("attempt", 2_000), ("call", 420000)]
    assert d["listed"] == 3


def test_open_lead_dials_limit_400_and_listed_count(as_user, world):
    a1 = world.person_ids["pa_a1"]
    start = datetime(2026, 10, 1, tzinfo=IST)
    d = dials_of(as_user, "pa_a1", LEAD, state(), packed(LEAD, [(start + timedelta(hours=h), 1_000, a1)
                                                                 for h in range(405)]))  # fmt: skip
    assert d["listed"] == 407
    assert len(d["rows"]) == 400
    assert [r["kind"] for r in d["rows"][:2]] == ["call", "call"]
    times = [datetime.fromisoformat(r["started_at"]) for r in d["rows"]]
    assert times == sorted(times, reverse=True)
    assert times[-1] == start + timedelta(hours=7)  # the 7 oldest dials are the ones not sent


def test_open_lead_dials_unknown_pa_gives_null_name(as_user, world):
    a2 = world.person_ids["pa_a2"]
    d = dials_of(as_user, "pa_a1", LEAD, state(), packed(LEAD, [
        (datetime(2026, 11, 5, 8, 0, tzinfo=IST), None, None),
        (datetime(2026, 11, 5, 9, 0, tzinfo=IST), None, a2),
    ]))  # fmt: skip
    assert [(r["pa_person_id"], r["pa_name"]) for r in d["rows"][:2]] == [(a2, "Fixture Advisor A2"), (None, None)]


def test_open_lead_out_of_scope_and_removed_still_not_found(as_user, world):
    setup = [state(), packed(LEAD, [(datetime(2026, 11, 5, 8, 0, tzinfo=IST), None, None)])]
    expect_error("not_found", as_user("pa_a2").call, "open_lead", rollback=True, setup=setup, p_lead_id=LEAD)
    removed = ("update private.lead set removed_at = now() where lead_id = %s", [LEAD])
    expect_error("not_found", as_user("leader").call, "open_lead", rollback=True, setup=[*setup, removed],
                 p_lead_id=LEAD)  # fmt: skip
    expect_error("not_found", as_user("leader").call, "lead_activity", rollback=True, setup=[*setup, removed],
                 p_lead_id=LEAD)  # fmt: skip


# ---------------------------------------------------------------------------
# Activity: one computed entry per IST day with dials
# ---------------------------------------------------------------------------


def test_activity_day_entries_counts_and_names(as_user, world):
    p = world.person_ids
    nov3 = datetime(2026, 11, 3, tzinfo=IST)
    nov6 = datetime(2026, 11, 6, tzinfo=IST)
    page = as_user("pa_a1").call("open_lead", rollback=True, p_lead_id=LEAD, setup=[
        state(kept_from=datetime(2026, 11, 1, tzinfo=IST)),
        packed(LEAD, [
            (nov3 + timedelta(hours=9, minutes=41), 20_000, p["pa_a2"]),
            (nov3 + timedelta(hours=17, minutes=45), None, None),
            *[(nov6 + timedelta(hours=9 + i), 1_000, p[k])
              for i, k in enumerate(("pa_solo", "pa_bulk", "pa_b1", "pa_a2", "pa_a1"))],
        ]),
    ])["activity"]  # fmt: skip
    ids = [r["source_id"] for r in page["rows"]]
    assert ids == ["dials:2026-11-06", f"E-{LEAD}-3", "dials:2026-11-04", f"E-{LEAD}-2", "dials:2026-11-03",
                   f"E-{LEAD}-1"]  # fmt: skip
    day = {r["source_id"]: r for r in page["rows"] if r["kind"] == "attempts_day"}
    nov3_entry = day["dials:2026-11-03"]
    assert nov3_entry["source"] == "salesforce" and nov3_entry["title"] is None
    assert datetime.fromisoformat(nov3_entry["occurred_at"]) == nov3 + timedelta(days=1, microseconds=-1)
    d3 = nov3_entry["detail"]
    assert (d3["dialled"], d3["connected"], d3["pa_count"], d3["pa_unknown"]) == (3, 1, 2, True)
    assert d3["pa_names"] == ["Fixture Advisor A1", "Fixture Advisor A2"]
    assert datetime.fromisoformat(d3["first_at"]) == nov3 + timedelta(hours=9, minutes=41)
    assert datetime.fromisoformat(d3["last_at"]) == nov3 + timedelta(hours=17, minutes=45)
    assert nov3_entry["actor_person_id"] is None
    # one advisor that day: named as the actor
    d4 = day["dials:2026-11-04"]
    assert (d4["detail"]["dialled"], d4["detail"]["connected"], d4["detail"]["pa_unknown"]) == (1, 1, False)
    assert (d4["actor_person_id"], d4["actor_name"]) == (p["pa_a1"], "Fixture Advisor A1")
    # five advisors: three names by name, the count says how many more
    d6 = day["dials:2026-11-06"]["detail"]
    assert (d6["dialled"], d6["connected"], d6["pa_count"], d6["pa_unknown"]) == (5, 0, 5, False)
    assert d6["pa_names"] == ["Fixture Advisor A1", "Fixture Advisor A2", "Fixture Advisor B1"]


def test_activity_day_entries_page_with_events_without_gaps_or_repeats(as_user, world, clean):
    su = clean
    bulk = world.person_ids["pa_bulk"]
    first = datetime(2026, 9, 1, 10, 0, tzinfo=IST)
    su.execute(*state(kept_from=datetime(2026, 8, 1, tzinfo=IST)))
    su.execute(*packed(BULK, [(first + timedelta(days=n), 1_000, bulk) for n in range(60)]))
    for n in range(10):
        su.execute(
            """insert into private.activity_event (source, source_id, lead_id, occurred_at, kind, title)
               values ('persona_hub', %s, %s, %s, 'status_change', 'Status changed')""",
            [f"DX-{n}", BULK, first + timedelta(days=6 * n, hours=2)],
        )
    api = as_user("leader")
    head = api.call("open_lead", p_lead_id=BULK)["activity"]
    assert len(head["rows"]) == 50 and head["next_cursor"]
    tail = api.call("lead_activity", p_lead_id=BULK, p_cursor=head["next_cursor"])
    assert len(tail["rows"]) == 20 and tail["next_cursor"] is None
    rows = head["rows"] + tail["rows"]
    keys = [(datetime.fromisoformat(r["occurred_at"]), r["source"], r["source_id"]) for r in rows]
    assert len(set(keys)) == 70
    assert keys == sorted(keys, reverse=True)
    assert sum(1 for r in rows if r["kind"] == "attempts_day") == 60


def test_activity_old_cursor_still_valid(as_user, world, clean):
    su = clean
    long_lead = "T-A1-001"
    api = as_user("pa_a1")
    head = api.call("open_lead", p_lead_id=long_lead)["activity"]  # before the dials are loaded
    cursor = head["next_cursor"]
    last = head["rows"][-1]
    last_key = (datetime.fromisoformat(last["occurred_at"]), last["source"], last["source_id"])
    su.execute(*state(kept_from=datetime(2026, 10, 1, tzinfo=IST)))
    su.execute(*packed(long_lead, [(datetime(2026, 10, 20, 9, 0, tzinfo=IST), 1_000, None)]))
    page = api.call("lead_activity", p_lead_id=long_lead, p_cursor=cursor)
    keys = [(datetime.fromisoformat(r["occurred_at"]), r["source"], r["source_id"]) for r in page["rows"]]
    assert keys and all(k < last_key for k in keys)
    assert keys == sorted(keys, reverse=True)


def test_activity_no_day_entries_before_kept_from_or_when_not_loaded(as_user, world):
    a1 = world.person_ids["pa_a1"]
    dial = packed(LEAD, [(datetime(2026, 11, 3, 9, 0, tzinfo=IST), 1_000, a1)])
    later = as_user("pa_a1").call("open_lead", rollback=True, p_lead_id=LEAD,
                                  setup=[state(kept_from=datetime(2026, 11, 4, tzinfo=IST)), dial])  # fmt: skip
    assert [r["source_id"] for r in later["activity"]["rows"] if r["kind"] == "attempts_day"] == ["dials:2026-11-04"]
    for setup in ([dial], [state(loaded=False), dial]):
        page = as_user("pa_a1").call("open_lead", rollback=True, p_lead_id=LEAD, setup=setup)
        assert [r["source_id"] for r in page["activity"]["rows"]] == [f"E-{LEAD}-3", f"E-{LEAD}-2", f"E-{LEAD}-1"]


# ---------------------------------------------------------------------------
# Who may run or read what
# ---------------------------------------------------------------------------


def test_lead_dial_rls_on_no_policies_no_api_role_grants(su):
    rls, owner = su.execute(
        "select relrowsecurity, pg_get_userbyid(relowner) from pg_class where oid = 'private.lead_dial'::regclass"
    ).fetchone()
    assert rls and owner == "hub_api"
    assert su.execute("select count(*) from pg_policies where schemaname = 'private' and tablename = 'lead_dial'"
                      ).fetchone()[0] == 0  # fmt: skip
    for role in API_ROLES:
        for target in ("private.lead_dial", "worker.lead_dial"):
            for privilege in ("select", "insert", "update", "delete"):
                assert not su.execute("select has_table_privilege(%s, %s, %s)", [role, target, privilege]).fetchone()[0]
    assert not su.execute("select has_table_privilege('hub_worker', 'private.lead_dial', 'select')").fetchone()[0]
    for privilege, expected in (("select", True), ("insert", True), ("update", True)):
        got = su.execute("select has_any_column_privilege('hub_worker', 'worker.lead_dial', %s)",
                         [privilege]).fetchone()[0]  # fmt: skip
        assert got is expected, privilege
    for privilege in ("delete", "truncate"):
        got = su.execute("select has_table_privilege('hub_worker', 'worker.lead_dial', %s)", [privilege]).fetchone()[0]
        assert got is False, privilege
    # the worker may not change the lead of a packed row
    assert not su.execute(
        "select has_column_privilege('hub_worker', 'worker.lead_dial', 'lead_id', 'update')").fetchone()[0]


def test_new_functions_closed_to_web_roles(su):
    for signature in ("private.lead_dials(text,integer)", "private.dial_days(text,timestamp with time zone)",
                      "worker.prune_dials(integer)"):  # fmt: skip
        for role in API_ROLES:
            assert not su.execute("select has_function_privilege(%s, %s, 'execute')", [role, signature]).fetchone()[0]
        expected = signature.startswith("worker.")
        assert su.execute("select has_function_privilege('hub_worker', %s, 'execute')", [signature]).fetchone()[0] \
            is expected  # fmt: skip


def test_lead_dial_shape_is_checked(su):
    su.execute("insert into private.lead (lead_id, status_bucket, stage) values ('T-DX-1', 'fu', 'new')")
    try:
        bad = [
            # arrays of different lengths
            ("T-DX-1", "2026-11-01T10:00Z", "2026-11-01T10:00Z", ["2026-11-01T10:00Z"], [], [None]),
            # first_at must be set exactly when there are dials
            ("T-DX-1", None, None, ["2026-11-01T10:00Z"], [1], [None]),
            # a null time
            ("T-DX-1", "2026-11-01T10:00Z", "2026-11-01T10:00Z", [None], [1], [None]),
        ]
        for row in bad:
            with pytest.raises(Exception, match="lead_dial_"), su.transaction():
                su.execute(PACKED, list(row))
        su.execute("insert into private.lead_dial (lead_id) values ('T-DX-1')")  # empty arrays are allowed
        su.execute("delete from private.lead where lead_id = 'T-DX-1'")
        assert su.execute("select count(*) from private.lead_dial where lead_id = 'T-DX-1'").fetchone()[0] == 0
    finally:
        su.execute("delete from private.lead where lead_id = 'T-DX-1'")


# ---------------------------------------------------------------------------
# The down file
# ---------------------------------------------------------------------------


def test_down_forgets_the_load_so_an_up_again_never_shows_dials_as_loaded(su, world):
    """Up, load, down (rollback), up again (roll forward): the table is new and empty, so the dials
    must read as not loaded, and a new load must not be taken for a finished one."""
    a1 = world.person_ids["pa_a1"]
    other = "select count(*) from private.sync_state where not (lane = 'facts' and source in ('dials', 'dials_load'))"
    dials_rows = "select count(*) from private.sync_state where lane = 'facts' and source in ('dials', 'dials_load')"
    with su.transaction(force_rollback=True):
        su.execute(*state())
        su.execute(
            "insert into private.sync_state (lane, source, detail) values ('facts', 'dials_load', %s)",
            [Jsonb({"cutoff": "2026-06-08T00:00:00+05:30", "chunk_leads": 20000, "leads_done": 4,
                    "lead_count": 4, "lead_set": "0" * 64, "chunks_done": 1, "finished": True})],
        )  # fmt: skip
        su.execute(*packed(LEAD, [(datetime(2026, 11, 5, 8, 0, tzinfo=IST), 1_000, a1)]))
        assert su.execute("select private.lead_dials(%s, 400)", [LEAD]).fetchone()[0]["complete"] is True
        others = su.execute(other).fetchone()[0]
        su.execute(DOWN.read_text(encoding="utf-8"))
        assert su.execute("select to_regclass('private.lead_dial')").fetchone()[0] is None
        assert su.execute(dials_rows).fetchone()[0] == 0
        assert su.execute(other).fetchone()[0] == others  # nothing else of sync_state is touched
        su.execute(UP.read_text(encoding="utf-8"))
        dials = su.execute("select private.lead_dials(%s, 400)", [LEAD]).fetchone()[0]
        assert dials["complete"] is False and dials["kept_from"] is None
        assert [r["kind"] for r in dials["rows"]] == ["call", "call"]  # the stored calls only
