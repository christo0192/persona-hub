"""The working-lead rule, pure. The database has the same rule as `private.lead_is_working`
(migration 20261222002900_lead_retention); a database test runs both on one table of cases.

A lead is working on IST day `at_day` when any of these holds:
- its entry date is unknown (kept: the safe default);
- its entry date is on or after the first of the month `months` months before `at_day`'s month;
- its entry date is after `at_day` (a future-dated cycle);
- its last activity (an IST date: the latest of its last dial, its latest call and its sale date)
  is on or after `at_day - quiet` days.

Only IST dates are compared, never instants: a call at 23:45 IST counts for that IST day.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from hub_worker.workdays import IST


def months_back(day: date, months: int) -> date:
    """The first of the month `months` months before `day`'s month (no day clamping: the month
    start is always a real date)."""
    index = day.year * 12 + (day.month - 1) - months
    return date(index // 12, index % 12 + 1, 1)


def ist_day(value: datetime | date | None) -> date | None:
    """The IST calendar day of an instant (an aware datetime), or a date as it is."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise ValueError("a naive datetime has no IST day; every instant needs its offset")
        return value.astimezone(IST).date()
    return value


def last_activity(*values: datetime | date | None) -> date | None:
    """The latest IST day among dials, calls and sale dates given (None when all are None)."""
    days = [d for d in (ist_day(v) for v in values) if d is not None]
    return max(days) if days else None


def is_working(
    entry_date: date | None, last_active: date | None, at_day: date, months: int, quiet: int
) -> bool:
    if entry_date is None:
        return True
    if entry_date >= months_back(at_day, months) or entry_date > at_day:
        return True
    return last_active is not None and last_active >= at_day - timedelta(days=quiet)
