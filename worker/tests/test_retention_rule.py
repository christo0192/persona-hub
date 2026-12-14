"""The working-lead rule (hub_worker.retention.rule) and the retention settings. Pure; every date
and id is invented. The database's copy of the rule is checked against this one in
tests/db/test_db_retention.py."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from hub_worker.config import ConfigError
from hub_worker.retention.rule import is_working, ist_day, last_activity, months_back
from hub_worker.retention.settings import RetentionSettings, check_line, load_retention_settings

# (entry date, last activity, at day, months, quiet, expected, why)
CASES = [
    (date(2026, 10, 1), None, date(2026, 12, 14), 2, 60, True, "first day of M-2"),
    (date(2026, 9, 30), None, date(2026, 12, 14), 2, 60, False, "last day of M-3, no activity"),
    (date(2026, 9, 30), None, date(2026, 12, 1), 2, 60, False, "on the 1st, M-3 just left"),
    (date(2026, 10, 1), None, date(2026, 12, 31), 2, 60, True, "last day of the month, M-2"),
    (date(2026, 11, 1), None, date(2027, 1, 5), 2, 60, True, "year wrap: November is M-2 of January"),
    (date(2026, 10, 31), None, date(2027, 1, 5), 2, 60, False, "year wrap: October is M-3 of January"),
    (date(2025, 11, 1), None, date(2026, 1, 1), 2, 60, True, "year wrap on 1 January"),
    (date(2027, 12, 31), None, date(2028, 2, 29), 2, 60, True, "leap February: December is M-2"),
    (date(2027, 11, 30), None, date(2028, 2, 29), 2, 60, False, "leap February: November is M-3"),
    (date(2026, 1, 15), date(2026, 10, 15), date(2026, 12, 14), 2, 60, True, "activity exactly Q days ago"),
    (date(2026, 1, 15), date(2026, 10, 14), date(2026, 12, 14), 2, 60, False, "activity Q + 1 days ago"),
    (None, None, date(2026, 12, 14), 2, 60, True, "unknown entry date stays"),
    (date(2027, 3, 1), None, date(2026, 12, 14), 2, 60, True, "future entry date"),
    (date(2026, 8, 1), None, date(2026, 12, 14), 4, 60, True, "four months back keeps August"),
    (date(2026, 1, 15), date(2026, 11, 14), date(2026, 12, 14), 2, 30, True, "quiet 30: 30 days ago"),
    (date(2026, 1, 15), date(2026, 11, 13), date(2026, 12, 14), 2, 30, False, "quiet 30: 31 days ago"),
]


@pytest.mark.parametrize(("entry", "last", "at", "months", "quiet", "expected", "why"), CASES)
def test_the_rule_on_month_edges_wraps_and_leap_years(entry, last, at, months, quiet, expected, why):
    assert is_working(entry, last, at, months, quiet) is expected, why


def test_month_start_never_clamps_a_day():
    assert months_back(date(2026, 3, 31), 1) == date(2026, 2, 1)
    assert months_back(date(2026, 1, 31), 2) == date(2025, 11, 1)
    assert months_back(date(2028, 2, 29), 12) == date(2027, 2, 1)


def test_an_instant_counts_on_its_ist_day():
    # 18:15 UTC on 14 August is 23:45 IST on 14 August; 18:45 UTC is 00:15 IST on the 15th
    assert ist_day(datetime(2026, 8, 14, 18, 15, tzinfo=UTC)) == date(2026, 8, 14)
    assert ist_day(datetime(2026, 8, 14, 18, 45, tzinfo=UTC)) == date(2026, 8, 15)
    assert ist_day(date(2026, 8, 14)) == date(2026, 8, 14)
    with pytest.raises(ValueError):
        ist_day(datetime(2026, 8, 14, 18, 15))


def test_last_activity_takes_the_latest_ist_day_of_dials_calls_and_sales():
    dial = datetime(2026, 10, 1, 19, 0, tzinfo=UTC)  # 2 October IST
    assert last_activity(dial, date(2026, 9, 30), None) == date(2026, 10, 2)
    assert last_activity(None, None) is None
    # a call at 23:45 IST on day D-60 still counts on D (Q = 60)
    at = date(2026, 12, 14)
    call = datetime(2026, 10, 15, 18, 15, tzinfo=UTC)  # 23:45 IST on 15 October = D-60
    assert is_working(date(2026, 1, 1), last_activity(call), at, 2, 60)
    late = datetime(2026, 10, 14, 18, 45, tzinfo=UTC)  # 00:15 IST on 15 October
    assert is_working(date(2026, 1, 1), last_activity(late), at, 2, 60)
    early = datetime(2026, 10, 14, 18, 15, tzinfo=UTC)  # 23:45 IST on 14 October = D-61
    assert not is_working(date(2026, 1, 1), last_activity(early), at, 2, 60)


def test_grace_is_the_rule_on_an_earlier_day():
    # on 3 December the old M-3 (September) has left the M0..M-2 window, but 7 days ago it had not
    entry = date(2026, 9, 20)
    assert not is_working(entry, None, date(2026, 12, 3), 2, 60)
    assert is_working(entry, None, date(2026, 11, 26), 2, 60)
    assert not is_working(entry, None, date(2026, 12, 8) - (date(2026, 12, 8) - date(2026, 12, 1)), 2, 60)


def test_settings_defaults_bounds_and_check_line():
    s = load_retention_settings({})
    assert s == RetentionSettings()
    assert (s.mode, s.months_back, s.quiet_days, s.grace_days, s.keep_enrolled) == ("off", 2, 60, 7, True)
    assert (s.night_max, s.batch, s.minutes, s.return_run_max) == (10_000, 500, 20, 500)
    assert check_line(s) == "retention: off"
    on = load_retention_settings(
        {"HUB_RETENTION_MODE": "DRY_RUN", "HUB_RETENTION_KEEP_ENROLLED": "off", "HUB_RETENTION_BATCH": "100"}
    )
    assert on.dry_run and not on.on and on.counting and not on.keep_enrolled and on.batch == 100
    assert on.opts() == {"months": 2, "quiet": 60, "grace": 7, "keep_enrolled": False}
    assert check_line(on).startswith("retention: dry_run; months back 2, quiet 60 days")
    for name, value in (
        ("HUB_RETENTION_MODE", "maybe"),
        ("HUB_RETENTION_MONTHS_BACK", "1"),
        ("HUB_RETENTION_MONTHS_BACK", "7"),
        ("HUB_RETENTION_QUIET_DAYS", "29"),
        ("HUB_RETENTION_QUIET_DAYS", "181"),
        ("HUB_RETENTION_GRACE_DAYS", "32"),
        ("HUB_RETENTION_KEEP_ENROLLED", "yes"),
        ("HUB_RETENTION_NIGHT_MAX", "60001"),
        ("HUB_RETENTION_BATCH", "99"),
        ("HUB_RETENTION_BATCH", "2001"),
        ("HUB_RETENTION_MINUTES", "0"),
        ("HUB_RETENTION_MINUTES", "121"),
        ("HUB_RETENTION_RETURN_RUN_MAX", "0"),
        ("HUB_RETENTION_RETURN_RUN_MAX", "5001"),
    ):
        with pytest.raises(ConfigError):
            load_retention_settings({name: value})


def test_facts_settings_carry_the_retention_settings():
    from hub_worker.sync.settings import load_facts_settings

    assert load_facts_settings({}).retention.mode == "off"
    assert load_facts_settings({"HUB_RETENTION_MODE": "on"}).retention.on
