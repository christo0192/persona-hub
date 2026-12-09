from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from datetime import time as dtime

import pytest

from hub_worker.config import load_settings
from hub_worker.health import evaluate
from hub_worker.scheduler import (
    HOUSEKEEPING_STEPS,
    LOOP_NAMES,
    Loop,
    LoopContext,
    Scheduler,
    WorkWindow,
    default_housekeeping,
    default_loops,
    facts_sync_times,
    run_housekeeping,
)
from hub_worker.workdays import IST

WINDOW = WorkWindow(dtime(8, 0), dtime(22, 0))


def ts(h: int, m: int = 0, s: int = 0, day: int = 2) -> float:
    return datetime(2026, 12, day, h, m, s, tzinfo=IST).timestamp()


class FakeClock:
    """Time that moves only when something sleeps or a body says so."""

    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def inline(fn: Callable[[], None], name: str) -> None:
    fn()


def sched(loops: list[Loop], clock: FakeClock, **kw: object) -> Scheduler:
    return Scheduler(loops, WINDOW, clock=clock, sleep=clock.sleep, spawn=inline, step_s=30.0, **kw)  # type: ignore[arg-type]


def counting(runs: Counter[str], name: str) -> Callable[[LoopContext], None]:
    def body(ctx: LoopContext) -> None:
        runs[name] += 1

    return body


def test_a_whole_working_day(caplog: pytest.LogCaptureFixture) -> None:
    clock = FakeClock(ts(7, 59))
    runs: Counter[str] = Counter()
    settings = load_settings({})
    loops = default_loops(settings, {n: counting(runs, n) for n in LOOP_NAMES})
    s = sched(loops, clock)
    with caplog.at_level(logging.INFO):
        assert s.run() == 0
    assert clock.now == ts(22, 0)  # stopped claiming at 22:00
    assert runs["poller"] == 14 * 12  # every 5 minutes, 08:00 to 21:55
    assert runs["facts_sync"] == 14  # 08:00 to 21:00 on the hour
    assert runs["codex_health"] == 14 * 4  # every 15 minutes
    assert runs["job_runner"] == 14 * 120  # every pass (5 s interval, 30 s passes)
    assert runs["lease_reclaimer"] == 14 * 60 + 1  # every minute, from 07:59: not tied to the window
    assert "end of working hours" in caplog.text
    assert s.stopping


def test_started_after_hours_runs_nothing() -> None:
    clock = FakeClock(ts(22, 30))
    runs: Counter[str] = Counter()
    s = sched([Loop("a", counting(runs, "a"), every_s=60, in_window=False)], clock)
    assert s.run() == 0 and not runs and clock.now == ts(22, 30)


def test_missed_slot_is_skipped_unless_run_on_start_says_so() -> None:
    runs: Counter[str] = Counter()
    times = (dtime(10, 0), dtime(11, 0))
    clock = FakeClock(ts(10, 20))
    s = sched([Loop("facts", counting(runs, "plain"), at=times)], clock)
    s.step()
    assert runs["plain"] == 0
    clock.now = ts(11, 0)
    s.step()
    s.step()
    assert runs["plain"] == 1
    clock = FakeClock(ts(10, 20))
    s = sched([Loop("facts", counting(runs, "stale"), at=times, run_on_start=lambda: True)], clock)
    s.step()
    s.step()
    assert runs["stale"] == 1  # at once, then not again until 11:00
    clock.now = ts(11, 0, 30)
    s.step()
    assert runs["stale"] == 2


def test_interval_loop_with_run_on_start_false_waits_one_interval() -> None:
    runs: Counter[str] = Counter()
    clock = FakeClock(ts(9, 0))
    s = sched([Loop("a", counting(runs, "a"), every_s=300, run_on_start=lambda: False)], clock)
    s.step()
    assert runs["a"] == 0
    clock.now += 300
    s.step()
    assert runs["a"] == 1


def test_window_loops_wait_for_the_start() -> None:
    runs: Counter[str] = Counter()
    clock = FakeClock(ts(7, 50))
    s = sched([Loop("a", counting(runs, "a"), every_s=60)], clock)
    for _ in range(19):  # 07:50 to 07:59:00
        s.step()
        clock.sleep(30)
    assert runs["a"] == 0
    clock.now = ts(8, 0)
    s.step()
    assert runs["a"] == 1


def test_a_failing_loop_is_logged_and_retried(caplog: pytest.LogCaptureFixture) -> None:
    runs: Counter[str] = Counter()

    def boom(ctx: LoopContext) -> None:
        runs["boom"] += 1
        raise RuntimeError("lead 9876543210 said something")

    clock = FakeClock(ts(9, 0))
    s = sched([Loop("boom", boom, every_s=60), Loop("ok", counting(runs, "ok"), every_s=60)], clock)
    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            s.step()
            clock.sleep(60)
    assert runs == Counter({"boom": 3, "ok": 3})
    assert s.stats()["boom"]["failures"] == 3 and s.stats()["ok"]["failures"] == 0
    assert "loop=boom tick failed" in caplog.text and "RuntimeError" in caplog.text
    assert "9876543210" not in caplog.text and "said something" not in caplog.text


def test_heartbeats_idle_running_and_beat() -> None:
    clock = FakeClock(ts(9, 0))
    seen: dict[str, float] = {}

    def long_body(ctx: LoopContext) -> None:
        clock.now += 200  # long work without a beat
        seen["before_beat"] = s.heartbeats()["long"]
        ctx.beat()
        seen["after_beat"] = s.heartbeats()["long"]
        seen["stale_now"] = evaluate(s.heartbeats(), clock.now, 120)[1].get("stale_loops", [])  # type: ignore[assignment]

    s = sched([Loop("long", long_body, every_s=3600), Loop("idle", lambda ctx: None, every_s=3600)], clock)
    s.step()
    assert seen["before_beat"] == ts(9, 0) and seen["after_beat"] == ts(9, 0) + 200
    assert seen["stale_now"] == ["idle"]  # the scheduler could not beat it while blocked inline
    assert s.heartbeats()["long"] == clock.now
    clock.now += 50
    s.step()  # idle pass beats every loop
    assert set(s.heartbeats().values()) == {clock.now}


def test_ticks_of_one_loop_never_overlap() -> None:
    clock = FakeClock(ts(9, 0))
    gate = threading.Event()
    started = Counter[str]()

    def slow(ctx: LoopContext) -> None:
        started["slow"] += 1
        gate.wait(5)

    def thread_spawn(fn: Callable[[], None], name: str) -> None:
        threading.Thread(target=fn, daemon=True).start()

    s = Scheduler([Loop("slow", slow, every_s=1)], WINDOW, clock=clock, spawn=thread_spawn)
    s.step()
    clock.now += 10
    s.step()
    s.step()
    assert started["slow"] == 1
    gate.set()


class TestGracefulStop:
    def _run(self, body: Callable[[LoopContext], None], drain_s: float) -> tuple[int, float, Scheduler]:
        entered = threading.Event()

        def wrapped(ctx: LoopContext) -> None:
            entered.set()
            body(ctx)

        s = Scheduler(
            [Loop("work", wrapped, every_s=3600)],
            WINDOW,
            clock=lambda: ts(12, 0),
            step_s=0.01,
            drain_s=drain_s,
        )
        result: list[int] = []
        t = threading.Thread(target=lambda: result.append(s.run()), daemon=True)
        t.start()
        assert entered.wait(5)
        t0 = time.monotonic()
        s.request_stop()
        t.join(10)
        assert not t.is_alive()
        return result[0], time.monotonic() - t0, s

    def test_in_flight_work_that_sees_the_stop_finishes(self) -> None:
        def body(ctx: LoopContext) -> None:
            while not ctx.stopping():
                time.sleep(0.005)

        code, took, s = self._run(body, drain_s=5.0)
        assert code == 0 and took < 2.0
        assert s.stats()["work"] == {"runs": 1, "failures": 0, "running": False}

    def test_drain_gives_up_after_the_limit_and_exits_zero(self, caplog: pytest.LogCaptureFixture) -> None:
        release = threading.Event()
        with caplog.at_level(logging.WARNING):
            code, took, _ = self._run(lambda ctx: release.wait(10), drain_s=0.2)
        release.set()
        assert code == 0 and 0.15 <= took < 2.0
        assert "drain time over" in caplog.text and "work" in caplog.text

    def test_the_drain_timeout_hook_runs_only_when_work_is_abandoned(self) -> None:
        release = threading.Event()
        hooked: list[bool] = []
        s = Scheduler(
            [Loop("work", lambda ctx: release.wait(10), every_s=3600)],
            WINDOW,
            clock=lambda: ts(12, 0),
            step_s=0.01,
            drain_s=0.2,
            on_drain_timeout=lambda: hooked.append(True),
        )
        t = threading.Thread(target=s.run, daemon=True)
        t.start()
        deadline = time.monotonic() + 5
        while not s.stats()["work"]["running"] and time.monotonic() < deadline:
            time.sleep(0.01)
        s.request_stop()
        t.join(5)
        release.set()
        assert hooked == [True]
        # a drain that finishes in time does not call it
        quiet: list[bool] = []
        s2 = Scheduler([Loop("work", lambda ctx: None, every_s=3600)], WINDOW, clock=lambda: ts(12, 0),
                       step_s=0.01, drain_s=1.0, on_drain_timeout=lambda: quiet.append(True))  # fmt: skip
        t2 = threading.Thread(target=s2.run, daemon=True)
        t2.start()
        time.sleep(0.1)
        s2.request_stop()
        t2.join(5)
        assert quiet == []

    def test_no_new_ticks_after_stop(self) -> None:
        runs: Counter[str] = Counter()
        clock = FakeClock(ts(9, 0))
        s = sched([Loop("a", counting(runs, "a"), every_s=1)], clock)
        s.step()
        s.request_stop()
        clock.now += 60
        assert s.step() == [] and runs["a"] == 1


def test_housekeeping_runs_every_step_once_and_exits_zero(caplog: pytest.LogCaptureFixture) -> None:
    done: list[str] = []

    def failing() -> None:
        done.append("reconciliation")
        raise RuntimeError("boom")

    bodies = {n: (lambda n=n: done.append(n)) for n in HOUSEKEEPING_STEPS if n != "reconciliation"}
    steps = default_housekeeping({**bodies, "reconciliation": failing})
    with caplog.at_level(logging.INFO):
        assert run_housekeeping(steps) == 0
    assert done == list(HOUSEKEEPING_STEPS)
    assert "failed=reconciliation" in caplog.text


def test_default_loop_set() -> None:
    settings = load_settings({})
    loops = default_loops(settings)
    assert [lp.name for lp in loops] == list(LOOP_NAMES)
    by = {lp.name: lp for lp in loops}
    assert by["poller"].every_s == 300 and by["codex_health"].every_s == 900
    assert by["lease_reclaimer"].every_s == 60 and by["lease_reclaimer"].in_window is False
    assert by["monitor"].every_s == 60 and by["monitor"].in_window is False  # /healthz warnings
    assert by["chat"].every_s == 2 and by["chat"].in_window is True  # the lead chat (HUB_CHAT_EVERY_S)
    assert by["facts_sync"].at == tuple(dtime(h, 0) for h in range(8, 22))
    assert facts_sync_times(WorkWindow(dtime(9, 30), dtime(12, 0))) == (dtime(10, 0), dtime(11, 0))
    with pytest.raises(ValueError, match="unknown loop"):
        default_loops(settings, {"nightly": lambda ctx: None})
    with pytest.raises(ValueError, match="unknown housekeeping"):
        default_housekeeping({"poller": lambda: None})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "Bad Name", "every_s": 1},
        {"name": "a"},
        {"name": "a", "every_s": 1, "at": (dtime(9, 0),)},
        {"name": "a", "every_s": 0},
        {"name": "a", "at": (dtime(9, 0), dtime(9, 0))},
    ],
)
def test_loop_definitions_are_checked(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        Loop(body=lambda ctx: None, **kwargs)  # type: ignore[arg-type]


def test_scheduler_and_window_checks() -> None:
    with pytest.raises(ValueError):
        WorkWindow(dtime(22, 0), dtime(8, 0))
    with pytest.raises(ValueError, match="distinct"):
        Scheduler([Loop("a", lambda c: None, every_s=1)] * 2, WINDOW)
    assert WINDOW.is_open(datetime.fromtimestamp(ts(8, 0), IST))
    assert not WINDOW.is_open(datetime.fromtimestamp(ts(22, 0), IST))
    assert WINDOW.past_stop(datetime.fromtimestamp(ts(23, 59), IST))
