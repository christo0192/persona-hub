from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from hub_worker.workdays import (
    IST,
    WorkCalendar,
    connected_today,
    days_since_connected,
    is_going_quiet,
    ist_date,
    promise_due,
    promise_state,
    today_ist,
)

MON = date(2026, 11, 30)  # a Monday
FRI = date(2026, 12, 4)
SAT = date(2026, 12, 5)


def utc(y: int, mo: int, d: int, h: int, mi: int) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


class TestToday:
    def test_ist_midnight_boundaries(self) -> None:
        # 23:59 IST on 1 Dec is 18:29 UTC; 00:01 IST on 2 Dec is 18:31 UTC on 1 Dec
        assert today_ist(utc(2026, 12, 1, 18, 29)) == date(2026, 12, 1)
        assert today_ist(utc(2026, 12, 1, 18, 31)) == date(2026, 12, 2)
        assert today_ist(datetime(2026, 12, 2, 0, 1, tzinfo=IST)) == date(2026, 12, 2)

    def test_other_offsets_are_converted(self) -> None:
        ny = timezone(timedelta(hours=-5))
        assert today_ist(datetime(2026, 12, 1, 14, 0, tzinfo=ny)) == date(2026, 12, 2)

    def test_naive_datetimes_are_refused(self) -> None:
        with pytest.raises(ValueError, match="naive"):
            today_ist(datetime(2026, 12, 1, 12, 0))
        with pytest.raises(ValueError, match="naive"):
            ist_date(datetime(2026, 12, 1, 12, 0))

    def test_default_now_is_aware(self) -> None:
        assert isinstance(today_ist(), date)


class TestWorkingDays:
    def test_default_is_monday_to_friday(self) -> None:
        cal = WorkCalendar()
        assert [cal.is_working_day(MON + timedelta(days=i)) for i in range(7)] == [True] * 5 + [False] * 2

    def test_add_counts_days_after_the_start(self) -> None:
        cal = WorkCalendar()
        assert cal.add_working_days(MON, 0) == MON
        assert cal.add_working_days(MON, 2) == date(2026, 12, 2)
        assert cal.add_working_days(FRI, 2) == date(2026, 12, 8)  # over the weekend
        assert cal.add_working_days(SAT, 2) == date(2026, 12, 8)  # start day not counted
        assert cal.add_working_days(SAT, 1) == date(2026, 12, 7)

    def test_holiday_and_working_saturday_from_the_table(self) -> None:
        cal = WorkCalendar.from_rows([(date(2026, 12, 7), False), (SAT, True)])
        assert cal.add_working_days(FRI, 1) == SAT
        assert cal.add_working_days(FRI, 2) == date(2026, 12, 8)  # Monday is a holiday

    def test_days_outside_the_table_use_the_default(self) -> None:
        cal = WorkCalendar.from_rows([(MON, True)])
        assert cal.is_working_day(date(2027, 3, 6)) is False  # a Saturday, not in the table

    def test_negative_and_impossible_requests(self) -> None:
        with pytest.raises(ValueError):
            WorkCalendar().add_working_days(MON, -1)
        rows = [(MON + timedelta(days=i), False) for i in range(4000)]
        with pytest.raises(ValueError, match="scan limit"):
            WorkCalendar.from_rows(rows).add_working_days(MON, 1)

    def test_conflicting_rows_and_datetimes_are_refused(self) -> None:
        with pytest.raises(ValueError, match="two different"):
            WorkCalendar.from_rows([(MON, True), (MON, False)])
        with pytest.raises(TypeError):
            WorkCalendar.from_rows([(datetime(2026, 12, 1, tzinfo=UTC), True)])


class TestPromises:
    def test_stated_due_date_wins(self) -> None:
        p = promise_due(FRI, date(2026, 12, 10), WorkCalendar())
        assert (p.due_on, p.due_source) == (date(2026, 12, 10), "stated")

    def test_undated_promise_is_due_two_working_days_later(self) -> None:
        p = promise_due(FRI, None, WorkCalendar())
        assert (p.due_on, p.due_source) == (date(2026, 12, 8), "default_2_working_days")

    def test_holiday_in_the_calendar_moves_the_default(self) -> None:
        cal = WorkCalendar.from_rows([(date(2026, 12, 8), False)])
        assert promise_due(FRI, None, cal).due_on == date(2026, 12, 9)

    def test_state(self) -> None:
        today = date(2026, 12, 8)
        assert promise_state(date(2026, 12, 7), today) == "overdue"
        assert promise_state(today, today) == "due_today"
        assert promise_state(date(2026, 12, 9), today) == "not_due"


class TestGoingQuiet:
    def test_three_calendar_days(self) -> None:
        today = date(2026, 12, 7)
        assert is_going_quiet(datetime(2026, 12, 4, 20, 0, tzinfo=IST), today) is True  # 3 days
        assert is_going_quiet(datetime(2026, 12, 5, 9, 0, tzinfo=IST), today) is False  # 2 days

    def test_the_ist_date_of_the_call_counts_not_the_utc_date(self) -> None:
        # 00:30 IST on 5 Dec is 19:00 UTC on 4 Dec
        call = utc(2026, 12, 4, 19, 0)
        assert days_since_connected(call, date(2026, 12, 7)) == 2
        assert is_going_quiet(call, date(2026, 12, 7)) is False

    def test_no_connected_call_counts_as_quiet(self) -> None:
        assert days_since_connected(None, MON) is None
        assert is_going_quiet(None, MON) is True

    def test_threshold_is_configurable(self) -> None:
        call = datetime(2026, 12, 1, 10, 0, tzinfo=IST)
        assert is_going_quiet(call, date(2026, 12, 5), quiet_days=5) is False
        assert is_going_quiet(call, date(2026, 12, 6), quiet_days=5) is True

    def test_connected_today_uses_ist(self) -> None:
        assert connected_today(utc(2026, 12, 1, 18, 31), date(2026, 12, 2)) is True
        assert connected_today(utc(2026, 12, 1, 18, 29), date(2026, 12, 2)) is False
        assert connected_today(None, date(2026, 12, 2)) is False
