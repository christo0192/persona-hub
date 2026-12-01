"""Resolve a spoken due date ("by Monday", "tomorrow", "15th December") against the call date.

Deterministic and deliberately narrow: anything vague ("next week", "soon", "end of the month")
resolves to None, and the promise then takes the default due date at read time (design 5.6).
Resolved dates must fall within MAX_DAYS after the call date, else None.

Rules, in order; the first that gives a valid date in range wins:
  1. an explicit date: "15/12", "15-12-2026", "15 December", "December 15", "15th of Dec",
     or a bare ordinal day "the 15th" (the next such day on or after the call date). A date
     without a year is the next such date on or after the call date;
  2. "day after tomorrow" -> +2; "tomorrow" -> +1; "today" / "tonight" / "this evening" -> +0;
  3. "in 3 days", "after three days", "3 days" -> +3 (one to ten, digits or words);
  4. a weekday ("Monday", "by Friday", "next Tuesday", "this Sunday") -> the first such day
     strictly after the call date. "next <weekday>" is read the same way (the nearest one);
     people use it both ways and the nearest is the conservative reading for a to-do list.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

MAX_DAYS = 90

_MONTHS = {
    m: i + 1
    for i, names in enumerate(
        [
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ]
    )
    for m in names
}
_WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}  # fmt: skip

_MONTH_ALT = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
# "." is not a date separator here: "10.30" is a time far more often than a date
_NUMERIC = re.compile(r"\b(\d{1,2})[/\-](\d{1,2})(?:[/\-](\d{2,4}))?\b")
_DAY_MONTH = re.compile(rf"\b{_DAY}(?:\s+of)?\s+({_MONTH_ALT})\b")
_MONTH_DAY = re.compile(rf"\b({_MONTH_ALT})\s+{_DAY}\b")
_ORDINAL = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b(?!\s+(?:week|month|year))")
_IN_DAYS = re.compile(r"\b(?:in|after|within)?\s*(\d{1,2}|" + "|".join(_NUMBER_WORDS) + r")\s+days?\b")
_WEEKDAY = re.compile(r"\b(" + "|".join(_WEEKDAYS) + r")\b")


def _ok(call_date: date, d: date | None) -> date | None:
    if d is None:
        return None
    return d if 0 <= (d - call_date).days <= MAX_DAYS else None


def _make(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _day_month(call_date: date, day: int, month: int, year: int | None) -> date | None:
    if year is not None:
        if year < 100:
            year += 2000
        return _make(year, month, day)
    d = _make(call_date.year, month, day)
    if d is not None and d < call_date:
        d = _make(call_date.year + 1, month, day)
    return d


def _explicit(t: str, call_date: date) -> date | None:
    m = _NUMERIC.search(t)
    if m:  # day/month[/year], the Indian order
        year = int(m.group(3)) if m.group(3) else None
        return _day_month(call_date, int(m.group(1)), int(m.group(2)), year)
    m = _DAY_MONTH.search(t)
    if m:
        return _day_month(call_date, int(m.group(1)), _MONTHS[m.group(2)], None)
    m = _MONTH_DAY.search(t)
    if m:
        return _day_month(call_date, int(m.group(2)), _MONTHS[m.group(1)], None)
    m = _ORDINAL.search(t)
    if m:
        day = int(m.group(1))
        d = _make(call_date.year, call_date.month, day)
        if d is None or d < call_date:
            nm = call_date.replace(day=1) + timedelta(days=32)
            d = _make(nm.year, nm.month, day)
        return d
    return None


def _relative(t: str, call_date: date) -> date | None:
    if "day after tomorrow" in t:
        return call_date + timedelta(days=2)
    if re.search(r"\btomorrow\b", t):
        return call_date + timedelta(days=1)
    if re.search(r"\b(today|tonight|this evening)\b", t):
        return call_date
    m = _IN_DAYS.search(t)
    if m:
        raw = m.group(1)
        n = int(raw) if raw.isdigit() else _NUMBER_WORDS[raw]
        return call_date + timedelta(days=n) if 1 <= n <= 10 else None
    m = _WEEKDAY.search(t)
    if m:
        ahead = (_WEEKDAYS[m.group(1)] - call_date.weekday()) % 7 or 7
        return call_date + timedelta(days=ahead)
    return None


def resolve_due(text: str | None, call_date: date) -> date | None:
    if not text:
        return None
    t = " ".join(text.lower().split())
    for rule in (_explicit, _relative):
        d = _ok(call_date, rule(t, call_date))
        if d is not None:
            return d
    return None
