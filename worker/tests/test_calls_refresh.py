"""The calls refresh's pure rules (sync.calls_refresh.plan and its helpers), its settings, and the
in-memory source's calls_between. No database, no BigQuery; every figure and id is invented."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from typing import Any

import pytest

from hub_worker.config import ConfigError
from hub_worker.sources import CallRow, InMemoryFactsSource
from hub_worker.sync import calls_refresh as cr
from hub_worker.sync.settings import CallsRefreshSettings, FactsSettings, load_calls_refresh_settings
from hub_worker.workdays import IST

GB = 1_000_000_000
FIXED = tuple(dtime(h) for h in (8, 11, 14, 17, 20))
STOP = dtime(22)
ON = CallsRefreshSettings(gap_min=30)


def ist(hour: int, minute: int = 0, day: int = 7) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


def decide(settings: CallsRefreshSettings = ON, **kw: Any) -> cr.Plan:
    args: dict[str, Any] = dict(
        now=ist(9, 30),
        stored={},
        calls_watermark=ist(8, 1),
        last_fixed_attempt=ist(8),
        resolvable=3,
        facts_times=FIXED,
        work_stop=STOP,
        room=None,
    )
    args.update(kw)
    return cr.plan(settings, **args)


def stored(now: datetime, settings: CallsRefreshSettings = ON, **kw: Any) -> dict[str, Any]:
    """A normalised detail of `now`'s day with some values set."""
    d = cr.normalise({}, settings, cr.ist_day(now))
    for k, v in kw.items():
        if isinstance(v, datetime):
            v = v.isoformat()
        d[k] = v
    return d


def test_off_reads_nothing_and_writes_nothing() -> None:
    off = CallsRefreshSettings()
    assert not off.on
    assert decide(off).outcome == cr.OFF

    def no_connection() -> Any:
        raise AssertionError("the refresh is off: no connection")

    refresher = cr.CallsRefresher(no_connection, off, FactsSettings(), cr.PollerSettings(), facts_times=FIXED,
                                  work_stop=STOP)  # fmt: skip
    source = InMemoryFactsSource()
    assert refresher.tick(source).outcome == cr.OFF
    assert source.calls_between_log == []


def test_throttle_counts_refreshes_and_fixed_runs() -> None:
    now = ist(9, 30)
    assert decide(now=now, last_fixed_attempt=now - timedelta(minutes=29)).outcome == "gap"
    assert decide(now=now, last_fixed_attempt=now - timedelta(minutes=30)).outcome == cr.READ
    # the last refresh attempt counts like a fixed run's start
    recent = stored(now, last_attempt_at=now - timedelta(minutes=14))
    assert decide(ON, now=now, stored=recent, last_fixed_attempt=ist(8)).outcome == "gap"
    gap15 = CallsRefreshSettings(gap_min=15)
    recent = stored(now, gap15, last_attempt_at=now - timedelta(minutes=14))
    assert decide(gap15, now=now, stored=recent, last_fixed_attempt=ist(8)).outcome == "gap"
    at15 = stored(now, gap15, last_attempt_at=now - timedelta(minutes=15))
    assert decide(gap15, now=now, stored=at15, last_fixed_attempt=ist(8)).outcome == cr.READ
    # a fixed run that started 5 minutes ago is the last attempt
    assert decide(gap15, now=now, stored=at15, last_fixed_attempt=now - timedelta(minutes=5)).outcome == "gap"


def test_no_read_just_before_a_fixed_run() -> None:
    gap15 = CallsRefreshSettings(gap_min=15)
    early = ist(8)
    assert decide(gap15, now=ist(10, 50), last_fixed_attempt=early).outcome == "fixed_run_soon"
    assert decide(gap15, now=ist(10, 45), last_fixed_attempt=early).outcome == "fixed_run_soon"  # 15 min
    assert decide(gap15, now=ist(10, 44), last_fixed_attempt=early).outcome == cr.READ
    # after the last fixed time the next one is tomorrow
    assert decide(gap15, now=ist(20, 30), last_fixed_attempt=ist(20)).outcome == cr.READ
    assert cr.next_fixed_in(ist(20, 30), FIXED, STOP, ist(20)) is None
    assert cr.next_fixed_in(ist(10, 50), FIXED, STOP, ist(8)) == timedelta(minutes=10)


def test_a_passed_time_counts_until_a_run_covers_it() -> None:
    """The 11:00 run, its start-up catch-up or its retry is still to come while no facts run
    covers 11:00: no read, and its reserve is still kept."""
    now = ist(11) + timedelta(seconds=30)
    for not_covering in (ist(8), ist(10, 54), None):
        assert cr.next_fixed_in(now, FIXED, STOP, not_covering) == timedelta(0)
        assert cr.due_runs(now, FIXED, STOP, not_covering) == 4  # 11 (pending), 14, 17, 20
    assert decide(now=ist(11, 20), last_fixed_attempt=ist(8)).outcome == "fixed_run_soon"
    # once a run covers the time, only the times ahead count
    assert cr.due_runs(now, FIXED, STOP, ist(11)) == 3
    assert cr.next_fixed_in(ist(11, 40), FIXED, STOP, ist(11, 2)) == timedelta(hours=2, minutes=20)
    assert decide(now=ist(11, 40), last_fixed_attempt=ist(11, 2)).outcome == cr.READ
    # a fixed run retried after its first attempt: the slot is covered, the gap still counts
    assert decide(now=ist(11, 20), last_fixed_attempt=ist(11, 5)).outcome == "gap"
    # before the first time of the day nothing has passed
    assert cr.due_runs(ist(7, 30), FIXED, STOP, None) == 5


def test_a_run_a_little_before_the_time_covers_it() -> None:
    """The scheduler's clock may run ahead of the database's: a run whose recorded start is up to
    5 minutes before the time covers it."""
    now = ist(11, 10)
    for early in (timedelta(seconds=1), timedelta(minutes=4), cr.SLOT_EARLY):
        assert cr.due_runs(now, FIXED, STOP, ist(11) - early) == 3, early
        assert cr.next_fixed_in(now, FIXED, STOP, ist(11) - early) == timedelta(hours=2, minutes=50)
    assert cr.due_runs(now, FIXED, STOP, ist(11) - cr.SLOT_EARLY - timedelta(seconds=1)) == 4


def test_a_run_of_the_previous_time_never_covers_the_next() -> None:
    """With fixed times 5 minutes apart, the run of the first does not cover the second."""
    close = (dtime(11), dtime(11, 5))
    now = ist(11, 6)
    assert cr.due_runs(now, close, STOP, ist(11)) == 1  # 11:05 still pending
    assert cr.due_runs(now, close, STOP, ist(10, 59)) == 1
    assert cr.due_runs(now, close, STOP, ist(11) + timedelta(seconds=1)) == 0
    # the first time of the day has no previous time: 5 minutes early is enough
    assert cr.due_runs(ist(8, 1), FIXED, STOP, ist(7, 55)) == 4


def test_a_time_no_run_covers_is_waited_for_30_minutes() -> None:
    late = ist(8)  # the last run, of 08:00; nothing started for 11:00
    assert cr.next_fixed_in(ist(11, 30), FIXED, STOP, late) == timedelta(0)
    assert cr.due_runs(ist(11, 30), FIXED, STOP, late) == 4
    assert cr.overdue_slot(ist(11, 30), FIXED, STOP, late) is None
    after = ist(11, 30) + timedelta(seconds=1)
    assert cr.next_fixed_in(after, FIXED, STOP, late) == timedelta(hours=2, minutes=30) - timedelta(seconds=1)
    assert cr.due_runs(after, FIXED, STOP, late) == 3  # 14, 17, 20: no longer kept for 11:00
    assert cr.overdue_slot(after, FIXED, STOP, late) == dtime(11)
    assert decide(now=ist(11, 20), last_fixed_attempt=late).outcome == "fixed_run_soon"
    assert decide(now=ist(11, 40), last_fixed_attempt=late).outcome == cr.READ


def test_nothing_resolvable_and_no_watermark() -> None:
    assert decide(resolvable=0).outcome == "nothing_resolvable"
    assert decide(calls_watermark=None).outcome == "no_calls_watermark"


def test_each_waiting_transcript_counts_for_two_reads_at_most() -> None:
    now = ist(11)
    ten, half = ist(10), ist(10, 30)
    second = cr.second_ok_read([ten], [half])
    assert second == ten
    assert cr.is_resolvable(ist(10, 20), None, second, now)  # one read after it
    assert not cr.is_resolvable(ist(9, 50), None, second, now)  # two reads after it
    # one successful read ever: everything counts
    assert cr.second_ok_read([ten], []) is None
    assert cr.is_resolvable(ist(9, 50), None, None, now)
    # the newest two of the four kinds of start, whichever kind
    assert cr.second_ok_read([ist(8), ist(5)], [ist(10, 45), ist(10, 15)]) == ist(10, 15)
    # a call older than a day is not a lag problem; an unknown call time counts
    assert not cr.is_resolvable(ist(10, 40), now - timedelta(hours=30), second, now)
    assert cr.is_resolvable(ist(10, 40), now - timedelta(hours=23), second, now)


@pytest.mark.parametrize(("now", "due"), [(ist(8, 45), 4), (ist(14, 45), 2), (ist(20, 45), 0)])
def test_the_reserve_follows_the_fixed_runs_still_due(now: datetime, due: int) -> None:
    reserve = (due + 1) * 4_500_000_000
    fixed = now - timedelta(minutes=40)  # the run of the time that passed has started
    assert cr.reserve_bytes(ON.run_reserve_bytes, now, FIXED, STOP, fixed) == reserve
    expected = cr.EXPECTED_BYTES_FIRST

    def room(left: int):
        return lambda keep: max(0, left - keep)

    below = decide(now=now, last_fixed_attempt=fixed, room=room(reserve + expected - 1))
    assert below.outcome == "allowance_low" and below.reserve == reserve
    assert decide(now=now, last_fixed_attempt=fixed, room=room(reserve + expected)).outcome == cr.READ
    assert decide(now=now, last_fixed_attempt=fixed, room=None).outcome == cr.READ
    # the last read's bytes replace the first guess
    measured = stored(now)
    measured["last"]["bytes"] = 2 * GB
    plan = decide(now=now, stored=measured, last_fixed_attempt=fixed, room=room(reserve + expected))
    assert plan.expected_bytes == 2 * GB and plan.outcome == "allowance_low"


def test_the_day_reads_cap() -> None:
    now = ist(9, 30)
    full = stored(now)
    full["today"]["reads"] = 48
    assert decide(now=now, stored=full).outcome == "day_reads_cap"
    full["today"]["reads"] = 47
    assert decide(now=now, stored=full).outcome == cr.READ


def test_failure_backoff() -> None:
    assert [cr.backoff_after(n) for n in (1, 2, 3, 4)] == [timedelta(minutes=m) for m in (15, 30, 60, 60)]
    now = ist(12)
    waiting = stored(now, next_allowed_at=now + timedelta(minutes=1), failures_in_row=2)
    assert decide(now=now, stored=waiting, last_fixed_attempt=ist(11)).outcome == "backoff"
    passed = stored(now, next_allowed_at=now - timedelta(minutes=1), failures_in_row=2)
    assert decide(now=now, stored=passed, last_fixed_attempt=ist(11)).outcome == cr.READ


def test_the_adaptive_gap() -> None:
    assert cr.next_gap(ON, 0) == 60 and cr.next_gap(ON, 1) == 30
    assert cr.next_gap(CallsRefreshSettings(gap_min=15), 0) == 30
    assert cr.next_gap(CallsRefreshSettings(gap_min=45), 0) == 60  # capped
    assert cr.next_gap(CallsRefreshSettings(gap_min=90), 0) == 90  # never below the setting
    now = ist(12)
    doubled = stored(now, gap_now_min=60, last_attempt_at=now - timedelta(minutes=45))
    assert decide(now=now, stored=doubled, last_fixed_attempt=ist(11)).outcome == "gap"
    reset = stored(now, gap_now_min=30, last_attempt_at=now - timedelta(minutes=45))
    assert decide(now=now, stored=reset, last_fixed_attempt=ist(11)).outcome == cr.READ
    # a stored doubled gap follows a changed setting
    changed = cr.normalise({"gap_now_min": 60}, CallsRefreshSettings(gap_min=15), now.date())
    assert changed["gap_now_min"] == 30


def test_stopped_for_today_and_the_next_day() -> None:
    now = ist(15)
    stop = stored(now, stopped_until=cr.next_midnight(now), last_attempt_at=ist(12))
    stop["today"].update(reads=40, refused=1, bytes=40 * GB)
    stop["today"]["skips"]["gap"] = 7
    assert decide(now=now, stored=stop, last_fixed_attempt=ist(14)).outcome == "stopped_for_today"
    morning = ist(8, 40, day=8)
    plan = decide(now=morning, stored=stop, last_fixed_attempt=ist(8, day=8))
    assert plan.outcome == cr.READ
    assert plan.detail["day"] == "2026-12-08" and plan.detail["stopped_until"] is None
    assert plan.detail["today"]["reads"] == 0 and plan.detail["today"]["skips"]["gap"] == 0
    assert cr.next_midnight(ist(23, 59)) == datetime(2026, 12, 8, tzinfo=IST)


def test_normalise_makes_an_odd_row_safe() -> None:
    odd = {"day": 5, "ok_reads": ["x", None], "last": "y", "today": {"reads": -3}}
    d = cr.normalise(odd, ON, ist(9).date())
    assert d["ok_reads"] == [] and d["today"]["reads"] == 0 and d["last"]["bytes"] == 0
    assert set(d["today"]["skips"]) == set(cr.SKIP_REASONS)
    today = ist(9).date()
    empty = cr.normalise({}, ON, today)
    for bad in ([1, 2], "text", 5, None, {"ok_reads": {"a": 1}}, {"ok_reads": 5}, {"ok_reads": "2026"},
                {"status": ["ok"], "skip_reason": {"gap": 1}, "error": 3, "today": [], "waiting": 7,
                 "last_attempt_at": 12, "next_allowed_at": ["x"], "gap_now_min": "60"}):  # fmt: skip
        assert cr.normalise(bad, ON, today) == empty, bad
        assert decide(stored=bad).outcome == cr.READ
    # every parseable start counts, the newest two kept, whatever their order
    mixed = cr.normalise({"ok_reads": ["x", ist(8).isoformat(), ist(9).isoformat()]}, ON, today)
    assert mixed["ok_reads"] == [ist(9).isoformat(), ist(8).isoformat()]


def test_the_remembered_detail_never_lets_the_throttle_move_back() -> None:
    now = ist(12)
    on_record = stored(now, last_attempt_at=ist(10), next_allowed_at=None, failures_in_row=0)
    on_record["today"]["reads"] = 3
    on_record["ok_reads"] = [ist(10).isoformat()]
    memory = stored(now, last_attempt_at=ist(11, 30), next_allowed_at=ist(11, 45), failures_in_row=1,
                    stopped_until=ist(23), gap_now_min=60)  # fmt: skip
    memory["today"]["reads"] = 4
    memory["ok_reads"] = [ist(11).isoformat()]
    for merged in (cr.merge_details(on_record, memory), cr.merge_details(memory, on_record)):
        assert merged["last_attempt_at"] == ist(11, 30).isoformat()
        assert merged["next_allowed_at"] == ist(11, 45).isoformat() and merged["failures_in_row"] == 1
        assert merged["stopped_until"] == ist(23).isoformat() and merged["gap_now_min"] == 60
        assert merged["today"]["reads"] == 4
        assert merged["ok_reads"] == [ist(11).isoformat(), ist(10).isoformat()]


def test_the_reserve_per_run_is_the_median_billed_within_bounds() -> None:
    setting = ON.run_reserve_bytes  # 4.5 GB
    assert cr.run_reserve(ON) == setting  # none recorded
    assert cr.run_reserve(ON, [2 * GB, 3 * GB, 4 * GB]) == setting  # never below the setting
    assert cr.run_reserve(ON, [5 * GB, 6 * GB, 7 * GB]) == 6 * GB  # the median
    assert cr.run_reserve(ON, [5 * GB, 50 * GB, 6 * GB]) == 6 * GB  # one heavy run does not count
    assert cr.run_reserve(ON, [20 * GB, 30 * GB, 6 * GB]) == 2 * setting  # never above twice it
    assert cr.run_reserve(ON, [0, 6 * GB]) == 6 * GB  # a run that records none adds nothing
    now = ist(14, 45)
    plan = decide(now=now, last_fixed_attempt=ist(14, 5), fixed_run_bytes=[6 * GB, 6 * GB, 7 * GB])
    assert plan.reserve == 3 * 6 * GB  # 17:00, 20:00 and one more
    low = decide(now=now, last_fixed_attempt=ist(14, 5), fixed_run_bytes=[6 * GB],
                 room=lambda keep: 3 * 6 * GB + cr.EXPECTED_BYTES_FIRST - keep - 1)  # fmt: skip
    assert low.outcome == "allowance_low"


def test_why_the_refresh_stays_off_at_start() -> None:
    assert cr.why_not_started(ON, facts_times=FIXED, facts_allowance=27 * GB + 1) is None  # 6 x 4.5 < cap
    for cap in (27 * GB, 25 * GB):
        why = cr.why_not_started(ON, facts_times=FIXED, facts_allowance=cap)
        assert why is not None and "HUB_CALLS_REFRESH_RUN_RESERVE_BYTES" in why
        assert f"{cap / 1e9:.1f} GB" in why and "27.0 GB" in why
    why = cr.why_not_started(ON, facts_times=FIXED, facts_allowance=None)
    assert why is not None and "day account" in why
    assert cr.why_not_started(CallsRefreshSettings(), facts_times=FIXED, facts_allowance=GB) is None  # off
    with pytest.raises(ConfigError):  # a bad setting still stops the start
        cr.check_settings(ON, FactsSettings(overlap=timedelta(days=1)))


def test_steady_state_of_reads_that_never_resolve() -> None:
    """Never-resolvable transcripts arrive on every poll all day: reads come at the gap and never
    more often; a read that resolves nothing doubles the gap (capped at 60), one that resolves a
    row keeps it at the setting. Simulated with the plan and the refresher's own gap rule."""
    for resolves, setting, expect in ((False, 30, 60), (True, 30, 30), (False, 15, 30), (False, 45, 60)):
        settings = CallsRefreshSettings(gap_min=setting)
        detail: dict[str, Any] = {}
        reads: list[datetime] = []
        now = ist(8, 5)
        while now < ist(22):
            plan = cr.plan(settings, now=now, stored=detail, calls_watermark=ist(8, 1),
                           last_fixed_attempt=None, resolvable=1, facts_times=(), work_stop=STOP,
                           room=None)  # fmt: skip
            detail = plan.detail
            if plan.outcome == cr.READ:
                reads.append(now)
                detail["last_attempt_at"] = now.isoformat()
                detail["gap_now_min"] = cr.next_gap(settings, 1 if resolves else 0)
                detail["today"]["reads"] += 1
            now += timedelta(minutes=5)
        gaps = {b - a for a, b in itertools.pairwise(reads)}
        assert gaps == {timedelta(minutes=expect)}, (resolves, setting)


def test_the_settings_and_their_bounds() -> None:
    assert load_calls_refresh_settings({}) == CallsRefreshSettings()
    for good in ("0", "10", "30", "180"):
        assert load_calls_refresh_settings({"HUB_CALLS_REFRESH_MIN": good}).gap_min == int(good)
    for bad in ("5", "9", "181", "-1", "x"):
        with pytest.raises(ConfigError):
            load_calls_refresh_settings({"HUB_CALLS_REFRESH_MIN": bad})
    assert load_calls_refresh_settings({"HUB_CALLS_REFRESH_DIALS": "off"}).dials is False
    assert load_calls_refresh_settings({"HUB_CALLS_REFRESH_DIALS": "ON"}).dials is True
    with pytest.raises(ConfigError):
        load_calls_refresh_settings({"HUB_CALLS_REFRESH_DIALS": "maybe"})
    reserve = "HUB_CALLS_REFRESH_RUN_RESERVE_BYTES"
    assert load_calls_refresh_settings({reserve: "1000000000"}).run_reserve_bytes == GB
    assert load_calls_refresh_settings({reserve: "50000000000"}).run_reserve_bytes == 50 * GB
    for bad in ("999999999", "50000000001"):
        with pytest.raises(ConfigError):
            load_calls_refresh_settings({reserve: bad})
    for bad in ("0", "201"):
        with pytest.raises(ConfigError):
            load_calls_refresh_settings({"HUB_CALLS_REFRESH_DAY_MAX_READS": bad})
    # the call age it looks back on must stay inside the read window, only while it is on
    one_day = FactsSettings(overlap=timedelta(days=1))
    cr.check_settings(CallsRefreshSettings(), one_day)
    with pytest.raises(ConfigError):
        cr.check_settings(ON, one_day)
    cr.check_settings(ON, FactsSettings())


def test_the_in_memory_source_logs_each_calls_read() -> None:
    t = datetime(2026, 12, 7, 6, 0, tzinfo=UTC)
    rows = [CallRow("C-A", "L-1", t - timedelta(hours=5), 400_000, True),
            CallRow("C-B", "L-1", t - timedelta(hours=1), 400_000, True)]  # fmt: skip
    source = InMemoryFactsSource(call_rows=rows)
    got = source.calls_between(t - timedelta(hours=2), None, name="calls_refresh", keep=7)
    assert [c.call_id for c in got] == ["C-B"]
    older = source.calls_between(t - timedelta(hours=6), t - timedelta(hours=2))
    assert [c.call_id for c in older] == ["C-A"]
    assert source.calls_between_log == [
        (t - timedelta(hours=2), None, "calls_refresh", 7),
        (t - timedelta(hours=6), t - timedelta(hours=2), "calls", 0),
    ]
    source.fail_on = "calls"
    with pytest.raises(RuntimeError):
        source.calls_between(t, None)
