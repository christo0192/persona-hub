"""The heartbeat helper of the facts run: beats between stages, from a helper thread
while a stage waits, never without a callback, and not for ever."""

from __future__ import annotations

import itertools
import threading
import time

import pytest

from hub_worker.sync.beat import Beater, as_beater


class FakeClock:
    """A clock the test moves; `advance` waits until the beater's helper thread has seen the new
    time, so what the thread does is decided by the test, not by thread timing."""

    def __init__(self) -> None:
        self.t = 1000.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.t

    def advance(self, seconds: float, beater: Beater | None = None) -> None:
        with self._lock:
            self.t += seconds
        if beater is None:
            return
        deadline = time.monotonic() + 5
        while (beater.observed or 0) < self.t:
            assert time.monotonic() < deadline, "the helper thread did not look at the clock"
            time.sleep(0.001)


def recorder(clock: FakeClock) -> tuple[list[float], Beater]:
    beats: list[float] = []
    return beats, Beater(lambda: beats.append(clock()), clock=clock, poll_s=0.001)


def gaps(beats: list[float], start: float, end: float) -> list[float]:
    points = [start, *beats, end]
    return [b - a for a, b in itertools.pairwise(points)]


def test_a_stage_keeps_the_heartbeat_fresh_for_ten_minutes() -> None:
    clock = FakeClock()
    beats, beater = recorder(clock)
    start = clock()
    with beater.stage("a long wait"):
        for _ in range(60):  # ten minutes in steps of 10 s
            clock.advance(10, beater)
    assert max(gaps(beats, start, clock())) <= 30  # every 20 s, seen within a 10 s step
    assert len(beats) >= 600 / 30


def test_a_stage_that_never_ends_is_helped_only_so_long() -> None:
    clock = FakeClock()
    beats, beater = recorder(clock)
    beater.stage_max_s = 120
    with beater.stage("stuck"):
        clock.advance(60, beater)
        clock.advance(60, beater)
        n = len(beats)
        clock.advance(60, beater)  # past the limit: the thread stops beating
        clock.advance(600)
        time.sleep(0.02)
        assert len(beats) == n
    assert beats[-1] == clock()  # the end of the stage beats again


def test_no_callback_no_thread_and_no_beat() -> None:
    before = threading.active_count()
    beater = as_beater(None)
    assert not beater.on
    with beater.stage("quiet"):
        assert threading.active_count() == before
    beater()  # nothing happens


def test_nested_stages_use_one_thread_and_plain_callbacks_are_wrapped() -> None:
    clock = FakeClock()
    beats, beater = recorder(clock)
    assert as_beater(beater) is beater
    with beater.stage("outer"):
        threads = threading.active_count()
        with beater.stage("inner"):
            assert threading.active_count() == threads
    assert len(beats) == 2  # the outer start and end


def test_a_failing_callback_never_fails_the_work() -> None:
    def boom() -> None:
        raise RuntimeError("no")

    beater = Beater(boom, poll_s=0.001)
    beater()
    with beater.stage("work"):
        pass


def test_bad_settings_refused() -> None:
    with pytest.raises(ValueError):
        Beater(lambda: None, every_s=0)
