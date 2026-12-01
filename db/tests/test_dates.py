"""Design 5.6: "today" in IST, working days from the calendar, promise due dates and the
to-do state computed at read time. The clock is driven by private.app_flag.clock_override
inside rolled-back transactions."""

from __future__ import annotations

from datetime import date

import pytest
from psycopg.types.json import Jsonb

from helpers import expect_error


def working(su, day: date, n: int, holidays=(), saturdays=()):
    with su.transaction(force_rollback=True):
        for h in holidays:
            su.execute("update private.work_calendar set is_working_day = false where day = %s", [h])
        for s in saturdays:
            su.execute("update private.work_calendar set is_working_day = true where day = %s", [s])
        return su.execute("select private.add_working_days(%s, %s)", [day, n]).fetchone()[0]


def test_add_working_days(su, world):
    friday = date(2026, 12, 4)
    assert working(su, friday, 0) == friday
    assert working(su, friday, 1) == date(2026, 12, 7)
    assert working(su, friday, 2) == date(2026, 12, 8)
    assert working(su, date(2026, 12, 5), 2) == date(2026, 12, 8)  # from a Saturday
    assert working(su, friday, 2, holidays=[date(2026, 12, 7)]) == date(2026, 12, 9)
    assert working(su, friday, 2, saturdays=[date(2026, 12, 5)]) == date(2026, 12, 7)
    # outside the prefilled calendar, Monday to Friday still count
    assert working(su, date(2031, 1, 3), 2) == date(2031, 1, 7)
    with pytest.raises(Exception, match="invalid_argument"):
        working(su, friday, -1)


def clock(value: str):
    return ("update private.app_flag set value = %s where name = 'clock_override'", [Jsonb(value)])


@pytest.mark.parametrize(
    ("now", "today"),
    [
        ("2026-12-02T23:59:00+05:30", "2026-12-02"),
        ("2026-12-03T00:01:00+05:30", "2026-12-03"),
        ("2026-12-02T18:29:00Z", "2026-12-02"),  # 23:59 IST
        ("2026-12-02T18:31:00Z", "2026-12-03"),  # 00:01 IST, still the 2nd in UTC
    ],
)
def test_today_is_ist(as_user, now, today):
    result = as_user("pa_a1").call("data_freshness", rollback=True, setup=[clock(now)])
    assert result["today"] == today


def date_setup(world, now: str, last_connected: str, promise_made: date | None = None, holiday: date | None = None):
    steps = [
        clock(now),
        ("""insert into private.lead (lead_id, owner_person_id, status_bucket, stage, n_attempts, n_connected,
                last_connected_at)
            values ('T-DATE-1', %s, 'fu', 'followup', 2, 1, %s)""",
         [world.person_ids["pa_solo"], last_connected]),
    ]
    if promise_made:
        steps.append((
            """insert into private.promise (lead_id, promise_key, made_by, what, made_on, due_source)
               values ('T-DATE-1', 'pk-date', 'advisor', 'Send synthetic details', %s, 'default_2_working_days')""",
            [promise_made]))
    if holiday:
        steps.append(("update private.work_calendar set is_working_day = false where day = %s", [holiday]))
    return steps


def state_at(as_user, world, **kw):
    card = as_user("pa_solo").call("open_lead", rollback=True, setup=date_setup(world, **kw), p_lead_id="T-DATE-1")
    return card["state"]


FRIDAY = date(2026, 12, 4)


@pytest.mark.parametrize(
    ("now", "holiday", "state", "todo", "due"),
    [
        ("2026-12-07T12:00:00+05:30", None, "promise_open", None, "2026-12-08"),
        ("2026-12-08T12:00:00+05:30", None, "due_today", "promise_due_today", "2026-12-08"),
        ("2026-12-08T23:59:00+05:30", None, "due_today", "promise_due_today", "2026-12-08"),
        ("2026-12-09T00:01:00+05:30", None, "overdue", "overdue_promise", "2026-12-08"),
        ("2026-12-08T12:00:00+05:30", date(2026, 12, 8), "promise_open", None, "2026-12-09"),
        ("2026-12-09T12:00:00+05:30", date(2026, 12, 8), "due_today", "promise_due_today", "2026-12-09"),
    ],
)
def test_promise_due_two_working_days(as_user, world, now, holiday, state, todo, due):
    # connected on the Sunday before, so "going quiet" does not mask the promise rules
    result = state_at(as_user, world, now=now, last_connected="2026-12-06T06:00:00Z", promise_made=FRIDAY,
                      holiday=holiday)
    assert result["todo_state"] == state
    assert result["promise_due"] == due
    if state == "promise_open":
        assert result["todo_reason"] is None
    else:
        assert result["todo_reason"] == todo


@pytest.mark.parametrize(
    ("now", "last_connected", "state", "todo"),
    [
        ("2026-12-07T12:00:00+05:30", "2026-12-05T04:30:00Z", "on_track", None),  # 2 days
        ("2026-12-08T12:00:00+05:30", "2026-12-05T04:30:00Z", "going_quiet", "going_quiet"),  # 3 days
        # 00:15 IST on the 9th is still the 8th in UTC: connected "today" in IST clears the to-do
        ("2026-12-09T10:00:00+05:30", "2026-12-08T18:45:00Z", "on_track", None),
        ("2026-12-09T10:00:00+05:30", "2026-12-08T18:15:00Z", "on_track", None),  # 23:45 IST on the 8th: 1 day
    ],
)
def test_going_quiet_and_connected_today(as_user, world, now, last_connected, state, todo):
    result = state_at(as_user, world, now=now, last_connected=last_connected)
    assert result["todo_state"] == state
    assert result["todo_reason"] == todo


def test_connected_today_clears_an_overdue_promise_from_calls_today(as_user, world):
    result = state_at(as_user, world, now="2026-12-10T12:00:00+05:30", last_connected="2026-12-10T03:00:00Z",
                      promise_made=FRIDAY)
    assert result["todo_state"] == "overdue"
    assert result["todo_reason"] is None


def test_calendar_edit_through_admin_moves_due_dates(as_user, su, world):
    admin = as_user("admin")
    admin.call("admin_set_work_day", p_day=date(2026, 12, 8), p_is_working=False, p_note="Synthetic holiday")
    try:
        result = state_at(as_user, world, now="2026-12-08T12:00:00+05:30", last_connected="2026-12-06T06:00:00Z",
                          promise_made=FRIDAY)
        assert result["promise_due"] == "2026-12-09"
    finally:
        admin.call("admin_set_work_day", p_day=date(2026, 12, 8), p_is_working=True)
    expect_error("invalid_argument", admin.call, "admin_set_work_day", p_day=date(2019, 1, 1), p_is_working=True)
