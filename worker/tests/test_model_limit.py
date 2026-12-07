"""The weekly limit floor (model_limit): readings, cadence, the stop, fail closed, the saved state,
the model runner's guard, the health warnings and the job runner's slots. Fake readers and the
fake CLI only; every figure is invented."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hub_worker.config import ConfigError, Settings, load_settings
from hub_worker.health import MonitorReading, evaluate, model_limit_conditions
from hub_worker.job_runner import JobRunner, RunnerSettings
from hub_worker.model_limit import (
    RETRY_FIRST_S,
    UNREAD_WARN_S,
    Hold,
    LimitGuard,
    LimitReading,
    LimitUnreadable,
    LimitWindow,
    StoredState,
    describe,
    parse_answer,
    parse_detail,
)
from hub_worker.model_runner import CodexRunner, RunStatus

WEEK = 10080
T0 = 1_800_000_000.0  # an invented "now", epoch seconds
RESETS = int(T0) + 3 * 86400


class Clock:
    def __init__(self, t: float = T0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


class Reader:
    """A fake limit reader: answers from a list of `used_percent` values (or exceptions), one per
    reading, the last one repeated. Counts the readings."""

    def __init__(self, clock: Clock, *answers: Any, minutes: int = WEEK, resets: int = RESETS) -> None:
        self.clock = clock
        self.answers = list(answers) or [40.0]
        self.calls = 0
        self.minutes = minutes
        self.resets = resets

    def __call__(self) -> LimitReading:
        a = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        if isinstance(a, BaseException):
            raise a
        if isinstance(a, LimitReading):
            return a
        return LimitReading((LimitWindow(float(a), self.minutes, self.resets),), "plus", self.clock())


class MemoryStore:
    def __init__(self) -> None:
        self.detail: dict[str, Any] | None = None
        self.saves = 0
        self.fail_load = False
        self.fail_save = False

    def load(self) -> StoredState | None:
        if self.fail_load:
            raise OSError("database gone")
        return parse_detail(self.detail or {})

    def save(self, detail: dict[str, Any]) -> None:
        if self.fail_save:
            raise OSError("database gone")
        self.detail = json.loads(json.dumps(detail))  # as the database would keep it
        self.saves += 1


def guard(clock: Clock, reader: Reader, floor: float = 33, store: MemoryStore | None = None,
          **kw: Any) -> LimitGuard:  # fmt: skip
    return LimitGuard(floor, reader=reader, store=store, clock=clock, **kw)


# ------------------------------------------------------------------ settings and parsing
def test_the_floor_is_off_by_default_and_read_from_the_settings() -> None:
    s = load_settings({})
    assert (s.model_floor_pct, s.model_limit_check_s, s.model_limit_check_runs) == (0.0, 300.0, 8)
    s = load_settings({"HUB_MODEL_WEEKLY_MIN_LEFT_PCT": "33", "HUB_MODEL_LIMIT_CHECK_S": "120",
                       "HUB_MODEL_LIMIT_CHECK_RUNS": "4"})  # fmt: skip
    assert (s.model_floor_pct, s.model_limit_check_s, s.model_limit_check_runs) == (33.0, 120.0, 4)
    for bad in ("-1", "101", "a third"):
        with pytest.raises(ConfigError, match="HUB_MODEL_WEEKLY_MIN_LEFT_PCT"):
            load_settings({"HUB_MODEL_WEEKLY_MIN_LEFT_PCT": bad})
    with pytest.raises(ConfigError, match="HUB_MODEL_LIMIT_CHECK_RUNS"):
        load_settings({"HUB_MODEL_LIMIT_CHECK_RUNS": "0"})


def test_off_takes_no_reading_and_holds_nothing() -> None:
    clock = Clock()
    reader = Reader(clock, 99.0)
    g = guard(clock, reader, floor=0)
    assert not g.on
    assert all(g.admit() is None for _ in range(20)) and g.holding() is None
    assert reader.calls == 0
    assert CodexRunner(load_settings({})).guard is None  # the runner has no guard either


def test_the_gate_answer_is_parsed_strictly() -> None:
    line = json.dumps({"primary": {"used_percent": 12.5, "window_minutes": 300, "resets_at": RESETS},
                       "secondary": {"used_percent": 61, "window_minutes": WEEK, "resets_at": RESETS},
                       "plan_type": "plus"})  # fmt: skip
    r = parse_answer(line + "\n", T0)
    assert r.plan_type == "plus" and len(r.windows) == 2
    assert r.weekly() == LimitWindow(61.0, WEEK, RESETS)
    for bad in (
        "",
        "not json",
        line + "\n" + line,
        json.dumps({"primary": None, "secondary": None, "plan_type": None}),
        json.dumps({"primary": {"used_percent": 1, "window_minutes": WEEK, "resets_at": RESETS},
                    "secondary": None, "plan_type": None, "account": "x"}),
        json.dumps({"primary": {"used_percent": "1", "window_minutes": WEEK, "resets_at": RESETS},
                    "secondary": None, "plan_type": None}),
        json.dumps({"primary": {"used_percent": 101, "window_minutes": WEEK, "resets_at": RESETS},
                    "secondary": None, "plan_type": None}),
    ):
        with pytest.raises(LimitUnreadable):
            parse_answer(bad, T0)
    odd_plan = json.dumps({"primary": {"used_percent": 1, "window_minutes": WEEK, "resets_at": RESETS},
                           "secondary": None, "plan_type": "<b>Team</b>"})  # fmt: skip
    assert parse_answer(odd_plan, T0).plan_type is None


def test_the_weekly_window_is_the_longest_of_at_least_six_days() -> None:
    short = LimitWindow(99.0, 300, RESETS)
    week = LimitWindow(20.0, WEEK, RESETS)
    assert LimitReading((short, week), None, T0).weekly() == week
    assert LimitReading((short,), None, T0).weekly() is None
    assert LimitReading((LimitWindow(5.0, 6 * 24 * 60, RESETS),), None, T0).weekly() is not None
    assert LimitReading((LimitWindow(5.0, 6 * 24 * 60 - 1, RESETS),), None, T0).weekly() is None


# ------------------------------------------------------------------ cadence
def test_a_new_reading_is_taken_after_the_time_limit() -> None:
    clock = Clock()
    reader = Reader(clock, 40.0)
    g = guard(clock, reader, check_s=300, check_runs=100)
    assert g.admit() is None and reader.calls == 1
    clock.advance(299)
    assert g.admit() is None and reader.calls == 1
    clock.advance(2)
    assert g.admit() is None and reader.calls == 2


def test_a_new_reading_is_taken_after_the_call_limit() -> None:
    clock = Clock()
    reader = Reader(clock, 40.0)
    g = guard(clock, reader, check_s=3600, check_runs=8)
    for _ in range(8):
        assert g.admit() is None
    assert reader.calls == 1
    assert g.admit() is None and reader.calls == 2  # the 9th call needs a new reading


def test_one_reading_at_a_time_across_slots() -> None:
    clock = Clock()
    started = threading.Event()

    class Slow(Reader):
        def __call__(self) -> LimitReading:
            started.set()
            time.sleep(0.3)
            return super().__call__()

    reader = Slow(clock, 40.0)
    g = guard(clock, reader)
    results: list[Hold | None] = []
    threads = [threading.Thread(target=lambda: results.append(g.admit())) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [None] * 4
    assert reader.calls == 1  # the other slots waited for it and used it


# ------------------------------------------------------------------ the stop
@pytest.mark.parametrize("used", [67.0, 67.5, 90.0, 100.0])
def test_at_or_under_the_floor_no_call_and_no_reading_until_the_reset(used: float) -> None:
    clock = Clock()
    reader = Reader(clock, used)
    g = guard(clock, reader, floor=33)
    hold = g.admit()
    assert hold == Hold("floor", RESETS + 60)
    assert g.holding() == hold
    for _ in range(5):
        clock.advance(3600)
        assert g.admit() == hold
    assert reader.calls == 1  # no new reading while stopped
    snap = g.snapshot()
    assert snap.stopped(clock()) and snap.weekly is not None and snap.weekly.left_percent <= 33


def test_just_above_the_floor_calls_run() -> None:
    clock = Clock()
    g = guard(clock, Reader(clock, 66.9), floor=33)
    assert g.admit() is None


def test_calls_resume_after_the_reset_with_a_new_reading(caplog: pytest.LogCaptureFixture) -> None:
    clock = Clock()
    reader = Reader(clock, 80.0, 2.0)
    g = guard(clock, reader, floor=33)
    assert g.admit() is not None
    clock.t = RESETS + 59
    assert g.admit() is not None and reader.calls == 1
    clock.t = RESETS + 60
    with caplog.at_level("INFO"):
        assert g.admit() is None
    assert reader.calls == 2
    assert g.holding() is None
    assert any("resume" in r.getMessage() for r in caplog.records)


def test_short_windows_are_ignored_and_a_reading_without_a_weekly_window_fails_closed() -> None:
    clock = Clock()
    busy_short = LimitReading((LimitWindow(99.0, 300, RESETS), LimitWindow(10.0, WEEK, RESETS)), None, T0)
    assert guard(clock, Reader(clock, busy_short)).admit() is None
    only_short = LimitReading((LimitWindow(1.0, 300, RESETS),), None, T0)
    hold = guard(clock, Reader(clock, only_short)).admit()
    assert hold is not None and hold.reason == "unread"


def test_a_reset_time_already_past_is_read_again_later_not_at_once() -> None:
    clock = Clock()
    reader = Reader(clock, 90.0, resets=int(T0) - 3600)
    g = guard(clock, reader)
    assert g.admit() == Hold("floor", T0 + RETRY_FIRST_S)


# ------------------------------------------------------------------ fail closed
def test_no_valid_reading_means_no_call_with_a_back_off() -> None:
    clock = Clock()
    reader = Reader(clock, LimitUnreadable("exit_65"))
    g = guard(clock, reader)
    waits = []
    for _ in range(6):
        hold = g.admit()
        assert hold is not None and hold.reason == "unread"
        waits.append(hold.until - clock())
        assert g.admit() == hold and g.holding() == hold  # no tight loop: no reading before the next try
        clock.t = hold.until
    assert waits == [300, 600, 1200, 1800, 1800, 1800]
    assert reader.calls == 6
    reader.answers = [40.0]
    assert g.admit() is None  # a good reading ends it
    assert g.snapshot().unread_since is None and g.snapshot().retry_at is None


def test_any_reader_error_fails_closed() -> None:
    clock = Clock()
    hold = guard(clock, Reader(clock, RuntimeError("boom"))).admit()
    assert hold is not None and hold.reason == "unread"


# ------------------------------------------------------------------ the saved state
def test_the_state_is_saved_and_a_stop_survives_a_restart() -> None:
    clock = Clock()
    store = MemoryStore()
    first = guard(clock, Reader(clock, 70.0), store=store)
    assert first.load()
    hold = first.admit()
    assert hold is not None and hold.reason == "floor"
    d = store.detail
    assert d is not None
    assert d["floor_pct"] == 33 and d["used_pct"] == 70 and d["left_pct"] == 30
    assert d["window_minutes"] == WEEK and d["plan_type"] == "plus" and d["stopped"] is True
    assert d["stopped_until"] == datetime.fromtimestamp(RESETS + 60, UTC).isoformat()
    assert d["resets_at"] == datetime.fromtimestamp(RESETS, UTC).isoformat()

    clock.advance(3600)  # the morning restart
    reader = Reader(clock, 10.0)
    second = guard(clock, reader, store=store)
    assert second.load()
    assert second.holding() == Hold("floor", RESETS + 60)
    assert second.admit() == Hold("floor", RESETS + 60)
    assert reader.calls == 0  # no reading: the saved stop holds
    snap = second.snapshot()
    assert snap.weekly is not None and round(snap.weekly.left_percent) == 30


def test_a_saved_stop_under_another_floor_is_not_carried_over() -> None:
    clock = Clock()
    store = MemoryStore()
    assert guard(clock, Reader(clock, 70.0), store=store).admit() is not None
    reader = Reader(clock, 70.0)
    lower = guard(clock, reader, floor=20, store=store)
    assert lower.admit() is None and reader.calls == 1  # a new reading under the new floor decides


def test_a_restart_needs_a_fresh_reading_before_a_call() -> None:
    clock = Clock()
    store = MemoryStore()
    assert guard(clock, Reader(clock, 40.0), store=store).admit() is None
    reader = Reader(clock, 40.0)
    again = guard(clock, reader, store=store)
    assert again.admit() is None and reader.calls == 1  # the saved reading never admits a call


def test_a_saved_state_that_cannot_be_read_fails_closed() -> None:
    clock = Clock()
    store = MemoryStore()
    store.fail_load = True
    reader = Reader(clock, 10.0)
    g = guard(clock, reader, store=store)
    assert not g.load()
    hold = g.admit()
    assert hold is not None and hold.reason == "unread" and reader.calls == 0
    store.fail_load = False
    clock.t = hold.until
    assert g.admit() is None and reader.calls == 1
    store.detail = {"stopped": True, "stopped_until": "next tuesday"}
    with pytest.raises(ValueError):
        store.load()


def test_a_failed_save_keeps_the_stop_in_memory_and_is_tried_again() -> None:
    clock = Clock()
    store = MemoryStore()
    store.fail_save = True
    g = guard(clock, Reader(clock, 70.0), store=store)
    assert g.admit() is not None and store.detail is None
    store.fail_save = False
    g.flush()  # the monitor loop's minute: saved while the stop still holds
    assert store.detail is not None and store.detail["stopped"] is True
    assert g.holding() == Hold("floor", RESETS + 60)


def test_a_reading_without_a_weekly_window_never_admits_a_call() -> None:
    clock = Clock()
    g = guard(clock, Reader(clock, 40.0))
    assert g.admit() is None
    g._reading = LimitReading((LimitWindow(1.0, 300, RESETS),), None, clock())  # as if corrupted
    hold = g.admit()
    assert hold is not None and hold.reason == "unread"


def test_the_back_off_survives_a_restart() -> None:
    clock = Clock()
    store = MemoryStore()
    hold = guard(clock, Reader(clock, LimitUnreadable("exit_1")), store=store).admit()
    assert hold is not None
    reader = Reader(clock, 10.0)
    again = guard(clock, reader, store=store)
    assert again.admit() == Hold("unread", hold.until) and reader.calls == 0


def test_check_describes_the_floor_and_the_saved_reading() -> None:
    clock = Clock()
    store = MemoryStore()
    guard(clock, Reader(clock, 70.0), store=store).admit()
    line = describe(33, store.load(), now=clock())
    assert line.startswith("model weekly limit floor: 33% left (HUB_MODEL_WEEKLY_MIN_LEFT_PCT)")
    assert "30.0% left (70.0% used) of the 10080-minute window" in line and "STOPPED until" in line
    assert describe(0, None).endswith("off (HUB_MODEL_WEEKLY_MIN_LEFT_PCT unset or 0); no reading saved yet")


# ------------------------------------------------------------------ the model runner's guard
@pytest.fixture
def fake_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CODEX_MODE", "ok")
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    return log


def _calls(log: Path) -> list[dict]:
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def test_the_runner_starts_no_cli_while_the_guard_holds(fake_settings: Callable[..., Settings],
                                                         fake_log: Path) -> None:  # fmt: skip
    clock = Clock()
    held = guard(clock, Reader(clock, 90.0))
    r = CodexRunner(fake_settings(), guard=held).run("a prompt")
    assert (r.status, r.reason, r.should_pause) == (RunStatus.HELD, "held_floor", True)
    assert _calls(fake_log) == []  # the CLI was never started
    probe = CodexRunner(fake_settings(), guard=held).health_check(queue_idle=True, now=clock())
    assert (probe.status, probe.probed) == ("held", False)
    assert _calls(fake_log) == []


def test_the_runner_reads_through_the_gate_request_and_counts_calls(
    fake_settings: Callable[..., Settings], fake_log: Path
) -> None:
    settings = fake_settings(HUB_MODEL_WEEKLY_MIN_LEFT_PCT="33", HUB_MODEL_LIMIT_CHECK_RUNS="2")
    runner = CodexRunner(settings)
    assert runner.guard is not None  # the floor is on: the runner always has a guard
    for _ in range(3):
        assert runner.run("a prompt").status is RunStatus.OK
    argvs = [c["argv"] for c in _calls(fake_log)]
    assert [a for a in argvs if "limits" in a] == [["limits", "-m", settings.model]] * 2
    assert ["limits" in a for a in argvs] == [True, False, False, True, False]


def test_a_failed_or_garbled_reading_starts_no_model_call(
    fake_settings: Callable[..., Settings], fake_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for answer in ("fail", "garbage"):
        monkeypatch.setenv("FAKE_CODEX_LIMITS", answer)
        runner = CodexRunner(fake_settings(HUB_MODEL_WEEKLY_MIN_LEFT_PCT="33"))
        with pytest.raises(LimitUnreadable):
            runner.read_limits()
        r = runner.run("a prompt")
        assert (r.status, r.reason) == (RunStatus.HELD, "held_unread")
    assert all("limits" in c["argv"] for c in _calls(fake_log))  # only readings, never a prompt


def test_the_runner_reading_parses_the_fake_gate_answer(fake_settings: Callable[..., Settings],
                                                        fake_log: Path) -> None:  # fmt: skip
    r = CodexRunner(fake_settings()).read_limits()
    assert r.weekly() == LimitWindow(40.0, WEEK, 1796897636) and r.plan_type == "plus"


# ------------------------------------------------------------------ health
def _snap(clock: Clock, used: Any, *, in_window: bool = True):
    g = guard(clock, Reader(clock, used))
    g.admit()
    return g, g.snapshot(in_window=in_window)


def test_health_warns_when_the_floor_is_reached() -> None:
    clock = Clock()
    _g, snap = _snap(clock, 75.0)
    warnings, body = model_limit_conditions(snap, clock())
    assert warnings == ["model_floor_reached"]
    assert body["model_left_pct"] == 25.0 and body["model_floor_pct"] == 33
    assert body["model_limit_resets_at"] == datetime.fromtimestamp(RESETS, UTC).isoformat()
    assert body["model_stopped_until"] == datetime.fromtimestamp(RESETS + 60, UTC).isoformat()
    _g, fine = _snap(clock, 10.0)
    assert model_limit_conditions(fine, clock())[0] == []


def test_health_warns_unread_after_thirty_minutes_in_working_hours_only() -> None:
    clock = Clock()
    g = guard(clock, Reader(clock, LimitUnreadable("exit_1")))
    g.admit()
    assert model_limit_conditions(g.snapshot(), clock())[0] == []
    clock.advance(UNREAD_WARN_S)
    assert model_limit_conditions(g.snapshot(), clock())[0] == ["model_limit_unread"]
    assert model_limit_conditions(g.snapshot(in_window=False), clock())[0] == []
    off = LimitGuard(0, reader=Reader(clock)).snapshot()
    assert model_limit_conditions(off, clock()) == ([], {})


def test_healthz_carries_the_floor_and_drops_queue_waiting_while_stopped() -> None:
    clock = Clock()
    _g, snap = _snap(clock, 75.0)
    reading = MonitorReading(read_at=clock(), in_window=True, facts_configured=False, facts_age_s=None,
                             waiting_jobs=40, oldest_wait_s=7200, model_paused=False, model_paused_until=None,
                             model_health_status="held", model_health_age_s=10)  # fmt: skip
    code, body = evaluate({"job_runner": clock()}, clock(), 120, lambda: reading, model_limit=lambda: snap)
    assert code == 200 and body["status"] == "warn"
    assert body["warnings"] == ["model_floor_reached"]  # no queue_waiting, and `held` is not failing
    assert body["model_left_pct"] == 25.0
    code, body = evaluate({"job_runner": clock()}, clock(), 120, lambda: reading, model_limit=lambda: None)
    assert "queue_waiting" in body["warnings"] and "model_floor_reached" not in body["warnings"]


# ------------------------------------------------------------------ the job runner's slots
class _Conn:
    closed = False

    def close(self) -> None:
        self.closed = True


def test_no_slot_claims_while_the_floor_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    import hub_worker.job_runner as jr

    claims: list[Any] = []
    monkeypatch.setattr(jr.queue, "claim_batch", lambda *a, **k: claims.append(a) or None)
    clock = Clock()
    held = guard(clock, Reader(clock, 90.0))
    held.admit()
    runner = JobRunner(lambda: _Conn(), object(), lambda: None, RunnerSettings(slots=2), guard=held)
    assert runner.tick().batches == 0 and claims == []
    clock.t = RESETS + 60  # the hold has ended: the slots claim again (and the next call reads first)
    runner.tick()
    assert len(claims) == 2
