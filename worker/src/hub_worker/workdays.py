"""Working calendar and the date rules of design section 5.6, as pure functions.

The database computes the same rules at read time in its own functions; this module keeps the
same semantics for the worker (default due dates written with promises, tests, and the nightly
cross-check). Choices on edge cases, stated so both copies agree:

- Today is the calendar date in India Standard Time. IST is a fixed UTC+05:30 offset (India has
  no daylight saving), so no time-zone database is needed.
- Naive datetimes are refused: every instant must carry its offset.
- `add_working_days(d, n)` counts working days strictly after `d`; `d` itself never counts, even
  when it is a working day (the prototype's `plusWork`). A promise made on Friday with the default
  of 2 is due on Tuesday; one made on Saturday is due on Tuesday too. n = 0 returns `d`.
- Days present in the calendar table follow the table. Days outside it follow the default the
  table is prefilled with: Monday to Friday are working days.
- A promise is overdue when its due date is before today, due today when equal (5.6).
- "Going quiet" counts calendar days from the IST date of the last connected call (the
  prototype's rule; owner decision O9 may switch to working days). A lead with no connected call
  counts as going quiet, as in the prototype; callers apply "new, no call yet" before it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), "IST")

# A calendar that marks every day as non-working would loop forever; no real rule needs more
# than this many days to find the next working day.
MAX_SCAN_DAYS = 3660


def _aware(ts: datetime) -> datetime:
    if ts.tzinfo is None or ts.tzinfo.utcoffset(ts) is None:
        raise ValueError("naive datetime: every instant must carry its UTC offset")
    return ts


def today_ist(now: datetime | None = None) -> date:
    """The calendar date in IST at `now` (default: the current instant)."""
    now = datetime.now(UTC) if now is None else _aware(now)
    return now.astimezone(IST).date()


def ist_date(ts: datetime) -> date:
    """The IST calendar date of an instant, e.g. the day a call was made on."""
    return _aware(ts).astimezone(IST).date()


@dataclass(frozen=True)
class WorkCalendar:
    """Working days from calendar rows (day -> is_working_day), defaulting to Monday to Friday."""

    overrides: Mapping[date, bool] = field(default_factory=dict)

    @classmethod
    def from_rows(cls, rows: Iterable[tuple[date, bool]]) -> WorkCalendar:
        table: dict[date, bool] = {}
        for day, working in rows:
            if not isinstance(day, date) or isinstance(day, datetime):
                raise TypeError("calendar rows must hold dates, not datetimes")
            if day in table and table[day] != bool(working):
                raise ValueError(f"calendar has two different values for {day.isoformat()}")
            table[day] = bool(working)
        return cls(table)

    def is_working_day(self, d: date) -> bool:
        if d in self.overrides:
            return self.overrides[d]
        return d.weekday() < 5

    def add_working_days(self, d: date, n: int) -> date:
        """The n-th working day after `d` (d itself not counted)."""
        if n < 0:
            raise ValueError("n must not be negative")
        current, counted, scanned = d, 0, 0
        while counted < n:
            current += timedelta(days=1)
            scanned += 1
            if scanned > MAX_SCAN_DAYS:
                raise ValueError("no working day found within the scan limit; check the calendar")
            if self.is_working_day(current):
                counted += 1
        return current


@dataclass(frozen=True)
class PromiseDue:
    due_on: date
    # "stated" or "default_2_working_days", the two values the schema allows (5.1). If owner
    # decision O9 changes the default, the label changes in the schema and here together.
    due_source: str


def promise_due(
    made_on: date, stated_due_on: date | None, calendar: WorkCalendar, default_workdays: int = 2
) -> PromiseDue:
    """Stated due date when there is one, else `default_workdays` working days after the call."""
    if stated_due_on is not None:
        return PromiseDue(stated_due_on, "stated")
    return PromiseDue(calendar.add_working_days(made_on, default_workdays), "default_2_working_days")


def promise_state(due_on: date, today: date) -> str:
    """'overdue' (due before today), 'due_today', or 'not_due'."""
    if due_on < today:
        return "overdue"
    if due_on == today:
        return "due_today"
    return "not_due"


def days_since_connected(last_connected_at: datetime | None, today: date) -> int | None:
    """Calendar days from the IST date of the last connected call to today; None if never."""
    if last_connected_at is None:
        return None
    return (today - ist_date(last_connected_at)).days


def is_going_quiet(last_connected_at: datetime | None, today: date, quiet_days: int = 3) -> bool:
    days = days_since_connected(last_connected_at, today)
    return days is None or days >= quiet_days


def connected_today(last_connected_at: datetime | None, today: date) -> bool:
    """Only a connected call made today (IST) clears a lead from today's calls."""
    return last_connected_at is not None and ist_date(last_connected_at) == today
