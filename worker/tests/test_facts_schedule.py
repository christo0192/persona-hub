"""The facts sync's times (HUB_FACTS_AT): parsing and validation, the loop's times, the start-up
rule (`slot_passed_since`), the `facts_stale` limit that follows the gaps between the times, and
`--check` refusing a bad value. Times are invented; nothing here reads a database or a source."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from datetime import time as dtime
from pathlib import Path

import pytest

import hub_worker.__main__ as cli
from hub_worker.config import (
    ConfigError,
    facts_max_age_for,
    facts_times,
    hourly_times,
    load_settings,
    longest_facts_gap_s,
)
from hub_worker.health import MonitorLimits, MonitorReading, conditions
from hub_worker.scheduler import (
    LOOP_NAMES,
    LoopContext,
    Scheduler,
    WorkWindow,
    default_loops,
    facts_sync_times,
    slot_passed_since,
)
from hub_worker.workdays import IST

FIVE = "08:00,11:00,14:00,17:00,20:00"
FIVE_TIMES = (dtime(8), dtime(11), dtime(14), dtime(17), dtime(20))
HOURLY = tuple(dtime(h) for h in range(8, 22))


def at(h: int, m: int = 0, s: int = 0, day: int = 2) -> datetime:
    return datetime(2026, 12, day, h, m, s, tzinfo=IST)


# ------------------------------------------------------------------ parsing and validation
def test_unset_or_blank_is_every_full_hour() -> None:
    for env in ({}, {"HUB_FACTS_AT": ""}, {"HUB_FACTS_AT": "   "}):
        s = load_settings(env)
        assert s.facts_at == () and facts_times(s) == HOURLY
    s = load_settings({"HUB_WORK_START": "09:30", "HUB_WORK_STOP": "12:00"})
    assert facts_times(s) == (dtime(10), dtime(11))


def test_times_are_read_sorted_and_trimmed() -> None:
    assert load_settings({"HUB_FACTS_AT": FIVE}).facts_at == FIVE_TIMES
    trimmed = load_settings({"HUB_FACTS_AT": " 20:00, 8:00 ,14:30"})
    assert trimmed.facts_at == (dtime(8), dtime(14, 30), dtime(20))
    one = load_settings({"HUB_FACTS_AT": "12:15"})
    assert one.facts_at == (dtime(12, 15),) and facts_times(one) == (dtime(12, 15),)
    # the window's own edges: the start is inside, the last minute before the stop is inside
    assert load_settings({"HUB_FACTS_AT": "08:00,21:59"}).facts_at == (dtime(8), dtime(21, 59))


@pytest.mark.parametrize(
    ("value", "needle"),
    [
        ("25:00", "is not a time of day"),
        ("08:60", "is not a time of day"),
        ("0800", "is not a time of day"),
        ("08:00:00", "is not a time of day"),
        ("8am", "is not a time of day"),
        ("08:00;11:00", "is not a time of day"),
        ("08:00,,11:00", "empty item"),
        ("08:00,", "empty item"),
        (",", "at least one"),
        (" , ", "at least one"),
        ("08:00,11:00,08:00", "08:00 more than once"),
        ("8:00,08:00", "08:00 more than once"),
        ("07:59,11:00", "07:59 outside the working window 08:00 to 22:00"),
        ("11:00,22:00", "22:00 outside the working window"),  # the stop is outside
        ("23:30,06:00", "06:00, 23:30 outside"),
    ],
)
def test_each_bad_value_names_the_setting_and_the_problem(value: str, needle: str) -> None:
    with pytest.raises(ConfigError, match="HUB_FACTS_AT") as e:
        load_settings({"HUB_FACTS_AT": value})
    assert needle in str(e.value)


def test_the_window_used_is_the_configured_one() -> None:
    env = {"HUB_WORK_START": "09:00", "HUB_WORK_STOP": "18:00"}
    with pytest.raises(ConfigError, match="08:00 outside the working window 09:00 to 18:00"):
        load_settings({**env, "HUB_FACTS_AT": "08:00,12:00"})
    assert load_settings({**env, "HUB_FACTS_AT": "09:00,17:59"}).facts_at == (dtime(9), dtime(17, 59))


# ------------------------------------------------------------------ the loop's times
def test_the_loop_runs_at_the_configured_times_or_every_full_hour() -> None:
    by = {lp.name: lp for lp in default_loops(load_settings({}))}
    assert by["facts_sync"].at == HOURLY
    by = {lp.name: lp for lp in default_loops(load_settings({"HUB_FACTS_AT": "20:00,08:00,14:00"}))}
    assert by["facts_sync"].at == (dtime(8), dtime(14), dtime(20))
    window = WorkWindow(dtime(8), dtime(22))
    assert facts_sync_times(window) == HOURLY == hourly_times(dtime(8), dtime(22))
    assert facts_sync_times(window, (dtime(17), dtime(11))) == (dtime(11), dtime(17))


class FakeClock:
    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _day(
    env: dict[str, str], start: datetime, run_on_start: Callable[[], bool] | None = None
) -> Counter[str]:
    runs: Counter[str] = Counter()

    def counting(name: str) -> Callable[[LoopContext], None]:
        return lambda ctx: runs.update([name])

    clock = FakeClock(start.timestamp())
    loops = default_loops(load_settings(env), {n: counting(n) for n in LOOP_NAMES}, facts_stale=run_on_start)
    s = Scheduler(loops, WorkWindow(dtime(8), dtime(22)), clock=clock, sleep=clock.sleep,
                  spawn=lambda fn, name: fn(), step_s=30.0)  # fmt: skip
    assert s.run() == 0
    return runs


def test_a_whole_day_with_five_times_runs_five_facts_syncs() -> None:
    assert _day({"HUB_FACTS_AT": FIVE}, at(7, 59))["facts_sync"] == 5
    assert _day({}, at(7, 59))["facts_sync"] == 14  # unset: unchanged


def test_a_restart_follows_the_start_up_rule() -> None:
    # restarted at 12:30 after a good run at 11:04: no catch-up, then 14:00, 17:00 and 20:00
    def rule(last: datetime) -> Callable[[], bool]:
        return lambda: slot_passed_since(FIVE_TIMES, last, at(12, 30))

    assert _day({"HUB_FACTS_AT": FIVE}, at(12, 30), rule(at(11, 4)))["facts_sync"] == 3
    # restarted at 12:30 when the last good run was 08:04 (the 11:00 run failed): runs at once too
    assert _day({"HUB_FACTS_AT": FIVE}, at(12, 30), rule(at(8, 4)))["facts_sync"] == 4


# ------------------------------------------------------------------ the start-up rule
@pytest.mark.parametrize(
    ("last", "now", "expected"),
    [
        (None, at(12, 0), True),  # first run ever
        (at(8, 4), at(10, 59, 59), False),  # just before the 11:00 slot
        (at(8, 4), at(11, 0), True),  # at the slot
        (at(8, 4), at(11, 0, 1), True),  # just after the slot
        (at(11, 0, 30), at(11, 30), False),  # a restart shortly after the slot's run
        (at(11, 0), at(11, 30), False),  # a run that ended exactly at the slot counts
        (at(10, 59, 59), at(11, 30), True),  # one second before the slot: the slot was missed
        (at(20, 5, day=2), at(2, 0, day=3), False),  # across midnight, nothing missed
        (at(17, 5, day=2), at(2, 0, day=3), True),  # across midnight, the 20:00 slot was missed
        (at(20, 5, day=2), at(7, 59, 59, day=3), False),  # before the day's first slot
        (at(20, 5, day=2), at(8, 0, day=3), True),  # at the day's first slot
        (at(9, 0, day=1), at(12, 0, day=3), True),  # days old
    ],
)
def test_slot_passed_since_with_five_times(last: datetime | None, now: datetime, expected: bool) -> None:
    assert slot_passed_since(FIVE_TIMES, last, now) is expected


def test_slot_passed_since_hourly_and_across_zones() -> None:
    assert slot_passed_since(HOURLY, at(9, 50), at(10, 2)) is True  # the 10:00 slot was missed
    assert slot_passed_since(HOURLY, at(10, 4), at(10, 59)) is False
    assert slot_passed_since(HOURLY, at(21, 5), at(7, 55, day=3)) is False  # the cron's early start
    # the database hands back UTC times: the slot is still read in IST
    last_utc = at(11, 4).astimezone(UTC)
    assert slot_passed_since(FIVE_TIMES, last_utc, at(13, 59).astimezone(UTC)) is False
    assert slot_passed_since(FIVE_TIMES, last_utc, at(14, 0).astimezone(UTC)) is True


# ------------------------------------------------------------------ the facts_stale limit
def test_the_limit_is_the_longest_gap_plus_one_hour() -> None:
    start, stop = dtime(8), dtime(22)
    assert longest_facts_gap_s(HOURLY, start, stop) == 3600
    assert facts_max_age_for(HOURLY, start, stop) == 7200  # today's 2 hours
    assert facts_max_age_for(FIVE_TIMES, start, stop) == 4 * 3600  # 3-hour gaps (20:00 to 22:00 is 2)
    uneven = (dtime(8), dtime(9), dtime(15))
    assert longest_facts_gap_s(uneven, start, stop) == 7 * 3600  # 15:00 to the stop
    assert facts_max_age_for((dtime(12),), start, stop) == 11 * 3600  # 12:00 to 22:00
    assert facts_max_age_for((dtime(10), dtime(11)), dtime(9, 30), dtime(12)) == 7200
    # from the window's start to a late first time counts as a gap
    assert longest_facts_gap_s((dtime(13), dtime(14)), start, dtime(15)) == 5 * 3600


def test_the_settings_carry_the_derived_limit_or_a_checked_override() -> None:
    assert load_settings({}).health_facts_max_age_s == 7200.0
    assert load_settings({"HUB_FACTS_AT": FIVE}).health_facts_max_age_s == 14400.0
    assert load_settings({"HUB_HEALTH_FACTS_MAX_AGE_S": "9000"}).health_facts_max_age_s == 9000.0
    assert load_settings({"HUB_HEALTH_FACTS_MAX_AGE_S": "3601"}).health_facts_max_age_s == 3601.0
    five = {"HUB_FACTS_AT": FIVE}
    assert load_settings({**five, "HUB_HEALTH_FACTS_MAX_AGE_S": "10801"}).health_facts_max_age_s == 10801.0
    for env in ({"HUB_HEALTH_FACTS_MAX_AGE_S": "3600"},  # not longer than the hourly gap
                {**five, "HUB_HEALTH_FACTS_MAX_AGE_S": "10800"},  # not longer than the 3-hour gap
                {**five, "HUB_HEALTH_FACTS_MAX_AGE_S": "7200"},  # today's value, too short for five
                {"HUB_HEALTH_FACTS_MAX_AGE_S": "soon"}):  # fmt: skip
        with pytest.raises(ConfigError, match="HUB_HEALTH_FACTS_MAX_AGE_S"):
            load_settings(env)


def _reading(age: float | None) -> MonitorReading:
    return MonitorReading(
        read_at=1000.0, in_window=True, facts_configured=True, facts_age_s=age, waiting_jobs=0,
        oldest_wait_s=None, model_paused=False, model_paused_until=None, model_health_status="ok",
        model_health_age_s=60.0,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("env", "age", "warns"),
    [
        ({}, 7200.0, False),  # hourly: at the limit
        ({}, 7201.0, True),  # hourly: just over (two hourly runs missed)
        ({"HUB_FACTS_AT": FIVE}, 7201.0, False),  # five a day: two hours is normal between runs
        ({"HUB_FACTS_AT": FIVE}, 14400.0, False),  # the 11:00 run failed, 08:04 good: at 12:04
        ({"HUB_FACTS_AT": FIVE}, 14401.0, True),  # and a second later
        ({"HUB_FACTS_AT": FIVE}, None, True),  # never a good run
    ],
)
def test_facts_stale_warns_past_the_limit_for_the_times(env: dict[str, str], age: float | None,
                                                        warns: bool) -> None:  # fmt: skip
    limits = MonitorLimits(facts_max_age_s=load_settings(env).health_facts_max_age_s)
    assert ("facts_stale" in conditions(_reading(age), 1000.0, limits)["warnings"]) is warns


# ------------------------------------------------------------------ the command line
def _env(example_dir: Path, **extra: str) -> dict[str, str]:
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_LOG_SALT": "a-test-salt-of-enough-length",
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": "postgresql://hub_worker@127.0.0.1:1/none",
        "HUB_BQ_PROJECT": "test-project",
        "HUB_BQ_TRANSCRIPT_TABLE": "test-project.dataset.table",
    }
    env.update(extra)
    return env


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        ({"HUB_FACTS_AT": "08:00,08:00"}, "HUB_FACTS_AT lists 08:00 more than once"),
        ({"HUB_FACTS_AT": "06:00"}, "HUB_FACTS_AT: 06:00 outside the working window"),
        ({"HUB_FACTS_AT": "noon"}, "HUB_FACTS_AT: 'noon' is not a time of day"),
        ({"HUB_FACTS_AT": FIVE, "HUB_HEALTH_FACTS_MAX_AGE_S": "7200"}, "HUB_HEALTH_FACTS_MAX_AGE_S (7200 s)"),
    ],
)
def test_check_refuses_a_bad_value(example_dir: Path, capsys: pytest.CaptureFixture[str],
                                   extra: dict[str, str], needle: str) -> None:  # fmt: skip
    for mode in (["--check"], []):
        assert cli.main(mode, _env(example_dir, **extra)) == 2
        err = capsys.readouterr().err
        assert "refusing to start" in err and needle in err


def test_check_describes_the_schedule() -> None:
    hourly = cli.describe_facts_schedule(load_settings({}))
    assert hourly.startswith("facts sync at 08:00, 09:00, 10:00") and "21:00 IST" in hourly
    assert "HUB_FACTS_AT unset" in hourly and "facts_stale after 120 minutes" in hourly
    five = cli.describe_facts_schedule(load_settings({"HUB_FACTS_AT": FIVE}))
    assert five == ("facts sync at 08:00, 11:00, 14:00, 17:00, 20:00 IST (HUB_FACTS_AT); "
                    "facts_stale after 240 minutes without a good run")  # fmt: skip
