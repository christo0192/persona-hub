"""The worker's scheduler (design 7.12): named loops on one process, each with a fixed interval or
wall-clock times in IST, a heartbeat per loop, the working-hours window, and a graceful stop.

Rules:
- A loop marked `in_window` runs only from `work_start` to `work_stop` (IST). At `work_stop` the
  process stops claiming work, waits for in-flight ticks and returns exit code 0. A process
  started at or after `work_stop` returns 0 at once; one started before `work_start` waits.
- Interval loops run as soon as they are allowed, then every `every_s` seconds from the start of
  the previous tick. Wall-clock loops run once per time slot; a slot that passed before the
  process started is skipped unless the loop's `run_on_start()` says to run at once.
- A tick never overlaps the previous tick of the same loop. A tick that raises is logged (type
  and place only, see `logs`) and the loop runs again at its next due time.
- Heartbeats: an idle loop is beaten by the scheduler on every pass; a running tick is not, so a
  body doing long work must call `ctx.beat()` at least once a minute (the health endpoint fails
  a loop whose heartbeat is older than `heartbeat_stale_s`).
- Stop (SIGTERM, SIGINT, `request_stop()` or `work_stop`): no new ticks start, bodies see
  `ctx.stopping()`, in-flight ticks get up to `drain_s` seconds, then `run()` returns 0. Ticks
  still running then are abandoned (their jobs come back through lease expiry, design 7.12).

`clock`, `sleep` and `spawn` are injected so tests run a whole working day instantly.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as dtime

from hub_worker.config import Settings, hourly_times
from hub_worker.logs import get_logger
from hub_worker.workdays import IST

log = get_logger(__name__)

_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")

# design 7.12 loop table
LOOP_NAMES = (
    "poller", "job_runner", "facts_sync", "codex_health", "lease_reclaimer", "monitor", "lead_load", "chat",
)  # fmt: skip
CHAT_EVERY_S = 2.0  # the lead chat's loop when idle (HUB_CHAT_EVERY_S)
POLLER_EVERY_S = 300.0  # 7.3: every 5 minutes
JOB_RUNNER_EVERY_S = 5.0  # "continuous": the real body works its queue with 2 slots per tick
CODEX_HEALTH_EVERY_S = 900.0  # 7.9: every 15 minutes
LEASE_RECLAIMER_EVERY_S = 60.0  # 7.12: every minute
MONITOR_EVERY_S = 60.0  # reads what /healthz reports as warnings (design 4.7 alerts)
LEAD_LOAD_EVERY_S = 30.0  # the lead loads (sync.lead_load; HUB_LEAD_LOAD_EVERY_S)
# design 7 "scheduled work, no model": the nightly housekeeping list, in order; plus the nightly
# production access check of design 10.2 and the weekly quality audit of design 7.8 (the one step
# that may call the model; off unless HUB_QUALITY_AUDIT is on). archive_mirror
# (hub_worker.archive.mirror, off unless HUB_ARCHIVE_MODE is set) sends the night's finished
# analysis to the warehouse archive after the prunes. retire_leads (hub_worker.retention.step)
# runs last: the night's statistics, prunes, archive and the export of the app-owned tables are
# all done before any lead is removed.
HOUSEKEEPING_STEPS = (
    "late_transcript_sweep",
    "reconciliation",
    "approach_stat",
    "persona_stat",
    "access_check",
    "quality_audit",
    "prune_history",
    "archive_mirror",
    "export_app_tables",
    "retire_leads",
)


@dataclass(frozen=True)
class WorkWindow:
    """Working hours in IST: loops in the window run from `start` until `stop`."""

    start: dtime
    stop: dtime

    def __post_init__(self) -> None:
        if not self.start < self.stop:
            raise ValueError("the working window must start before it stops")

    def is_open(self, at: datetime) -> bool:
        t = at.astimezone(IST).time()
        return self.start <= t < self.stop

    def past_stop(self, at: datetime) -> bool:
        return at.astimezone(IST).time() >= self.stop


class LoopContext:
    """What a loop body may use: its name, whether the process is stopping, and `beat()`."""

    def __init__(self, scheduler: Scheduler, name: str) -> None:
        self._scheduler = scheduler
        self.name = name

    def stopping(self) -> bool:
        return self._scheduler.stopping

    def beat(self) -> None:
        self._scheduler.beat(self.name)


LoopBody = Callable[[LoopContext], None]


@dataclass(frozen=True)
class Loop:
    name: str
    body: LoopBody
    every_s: float | None = None
    at: tuple[dtime, ...] = ()
    in_window: bool = True
    run_on_start: Callable[[], bool] | None = None

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.name):
            raise ValueError("a loop name is 1 to 40 of a-z, 0-9 and _, starting with a letter")
        if (self.every_s is None) == (not self.at):
            raise ValueError(f"loop {self.name}: give either every_s or at times, not both or neither")
        if self.every_s is not None and self.every_s <= 0:
            raise ValueError(f"loop {self.name}: every_s must be positive")
        if self.at and len(set(self.at)) != len(self.at):
            raise ValueError(f"loop {self.name}: at times must be distinct")


@dataclass
class _State:
    loop: Loop
    heartbeat: float
    last_start: float | None = None
    last_slot: datetime | None = None
    force: bool = False
    running: bool = False
    runs: int = 0
    failures: int = 0


def _thread(fn: Callable[[], None], name: str) -> None:
    # daemon: a tick still running after the drain must not hold the process open
    threading.Thread(target=fn, name=f"loop-{name}", daemon=True).start()


def _latest_slot(times: Iterable[dtime], now: datetime) -> datetime | None:
    """The latest wall-clock slot at or before `now` (today or yesterday, IST)."""
    local = now.astimezone(IST)
    best: datetime | None = None
    for day in (local.date(), local.date() - timedelta(days=1)):
        for t in times:
            cand = datetime.combine(day, t, IST)
            if cand <= local and (best is None or cand > best):
                best = cand
        if best is not None:
            return best
    return best


class Scheduler:
    def __init__(
        self,
        loops: Sequence[Loop],
        window: WorkWindow,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], object] | None = None,
        spawn: Callable[[Callable[[], None], str], None] = _thread,
        step_s: float = 1.0,
        drain_s: float = 75.0,
        drain_clock: Callable[[], float] = time.monotonic,
        on_drain_timeout: Callable[[], None] | None = None,
    ) -> None:
        names = [lp.name for lp in loops]
        if not names or len(set(names)) != len(names):
            raise ValueError("loops need distinct names, and at least one loop")
        self.window = window
        self._clock = clock
        self._stop = threading.Event()
        self._sleep = sleep if sleep is not None else self._stop.wait
        self._spawn = spawn
        self.step_s = step_s
        self.drain_s = drain_s
        self._drain_clock = drain_clock
        self._on_drain_timeout = on_drain_timeout
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        now = clock()
        now_dt = self._as_dt(now)
        self._states: dict[str, _State] = {}
        for lp in loops:
            st = _State(lp, heartbeat=now)
            if lp.at:
                st.last_slot = _latest_slot(lp.at, now_dt)  # a slot that already passed is skipped
            if lp.run_on_start is not None:
                st.force = bool(lp.run_on_start())
                if lp.every_s is not None and not st.force:
                    st.last_start = now  # first run one interval from now
            self._states[lp.name] = st

    # ------------------------------------------------------------ state shared with other threads
    @staticmethod
    def _as_dt(ts: float) -> datetime:
        return datetime.fromtimestamp(ts, IST)

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def request_stop(self) -> None:
        if not self._stop.is_set():
            log.info("stop requested: no new work will be claimed")
        self._stop.set()

    def beat(self, name: str) -> None:
        with self._lock:
            self._states[name].heartbeat = self._clock()

    def heartbeats(self) -> dict[str, float]:
        with self._lock:
            return {n: st.heartbeat for n, st in self._states.items()}

    def stats(self) -> dict[str, dict[str, int | bool]]:
        with self._lock:
            return {
                n: {"runs": st.runs, "failures": st.failures, "running": st.running}
                for n, st in self._states.items()
            }

    # ------------------------------------------------------------ scheduling
    def _due(self, st: _State, now: float, now_dt: datetime) -> bool:
        lp = st.loop
        if lp.in_window and not self.window.is_open(now_dt):
            return False
        if st.force:
            return True
        if lp.every_s is not None:
            return st.last_start is None or now - st.last_start >= lp.every_s
        slot = _latest_slot(lp.at, now_dt)
        return slot is not None and (st.last_slot is None or slot > st.last_slot)

    def _tick(self, st: _State) -> None:
        name = st.loop.name
        ok = False
        try:
            st.loop.body(LoopContext(self, name))
            ok = True
        except Exception:
            log.error("loop=%s tick failed; it runs again at its next due time", name, exc_info=True)
        finally:
            with self._changed:
                st.running = False
                st.runs += 1
                st.failures += 0 if ok else 1
                st.heartbeat = self._clock()
                self._changed.notify_all()

    def step(self) -> list[str]:
        """One scheduling pass: beat idle loops and start every loop that is due."""
        now = self._clock()
        now_dt = self._as_dt(now)
        started: list[str] = []
        for name, st in self._states.items():
            with self._lock:
                if st.running:
                    continue
                st.heartbeat = now
                if self._stop.is_set() or not self._due(st, now, now_dt):
                    continue
                st.running = True
                st.last_start = now
                st.force = False
                if st.loop.at:
                    st.last_slot = _latest_slot(st.loop.at, now_dt)
            started.append(name)
            self._spawn(lambda st=st: self._tick(st), name)
        return started

    def run(self) -> int:
        """Run until stopped or until the end of working hours; returns the exit code (0)."""
        if self.window.past_stop(self._as_dt(self._clock())):
            log.info("outside working hours: nothing to run")
            return 0
        log.info("scheduler started with %d loops", len(self._states))
        while not self._stop.is_set():
            if self.window.past_stop(self._as_dt(self._clock())):
                log.info("end of working hours: stop claiming")
                self.request_stop()
                break
            self.step()
            self._sleep(self.step_s)
        return self._drain()

    def _drain(self) -> int:
        deadline = self._drain_clock() + self.drain_s
        abandoned = False
        with self._changed:
            while True:
                busy = sorted(n for n, st in self._states.items() if st.running)
                if not busy:
                    break
                remaining = deadline - self._drain_clock()
                if remaining <= 0:
                    log.warning("drain time over; leaving in-flight loops: %s", ",".join(busy))
                    abandoned = True
                    break
                self._changed.wait(min(remaining, 1.0))
        if abandoned and self._on_drain_timeout is not None:
            # e.g. end the model's child processes, so nothing outlives the process; the jobs
            # those loops held come back through lease expiry (design 7.12)
            try:
                self._on_drain_timeout()
            except Exception:
                log.error("the drain-timeout hook failed", exc_info=True)
        log.info("scheduler stopped")
        return 0


# ------------------------------------------------------------------ housekeeping mode
def run_housekeeping(steps: Sequence[tuple[str, Callable[[], object]]]) -> int:
    """Run the nightly list once, in order. A step that raises is logged and the next one runs.
    Always returns 0: a non-zero exit would make the platform restart the machine and run every
    step again; failures are visible in the log (and, once it exists, the run log table)."""
    failed: list[str] = []
    for name, fn in steps:
        log.info("housekeeping step=%s start", name)
        try:
            fn()
        except Exception:
            failed.append(name)
            log.error("housekeeping step=%s failed", name, exc_info=True)
    log.info("housekeeping finished failed=%s", ",".join(failed) or "none")
    return 0


# ------------------------------------------------------------------ the real loop set, placeholder bodies
def placeholder(name: str) -> LoopBody:
    def body(ctx: LoopContext) -> None:
        log.debug("loop=%s placeholder: nothing to do yet", name)

    return body


def facts_sync_times(window: WorkWindow, at: Sequence[dtime] = ()) -> tuple[dtime, ...]:
    """The facts sync's times: `at` (HUB_FACTS_AT), sorted, or, when empty, every full hour inside
    the window (design 7.12: at :00, 08:00 to 21:00 for 08:00 to 22:00)."""
    return tuple(sorted(at)) if at else hourly_times(window.start, window.stop)


def slot_passed_since(times: Sequence[dtime], last: datetime | None, now: datetime) -> bool:
    """The facts sync's start-up rule: True when there was no good run yet, or when one of
    `times` (IST, today or yesterday) passed after `last` and at or before `now`, i.e. a slot was
    missed. A restart shortly after a run waits for the next slot; one after a missed slot runs at
    once. `last` and `now` are aware datetimes."""
    if last is None:
        return True
    slot = _latest_slot(times, now)
    return slot is not None and slot > last


def default_loops(
    settings: Settings,
    bodies: Mapping[str, LoopBody] | None = None,
    *,
    facts_stale: Callable[[], bool] | None = None,
    lead_load_every_s: float = LEAD_LOAD_EVERY_S,
) -> list[Loop]:
    """The design 7.12 loop set. Bodies not given are placeholders that do nothing. The facts
    sync runs at `facts_times(settings)` (HUB_FACTS_AT, or every full hour). `facts_stale`
    answers "has a facts time passed since the last good facts run?" (`slot_passed_since`;
    needs the database; until then the facts sync waits for its next slot)."""
    given = dict(bodies or {})
    unknown = set(given) - set(LOOP_NAMES)
    if unknown:
        raise ValueError(f"unknown loop names: {sorted(unknown)}")
    body = {n: given.get(n) or placeholder(n) for n in LOOP_NAMES}
    window = WorkWindow(settings.work_start, settings.work_stop)
    return [
        Loop("poller", body["poller"], every_s=POLLER_EVERY_S),
        Loop("job_runner", body["job_runner"], every_s=JOB_RUNNER_EVERY_S),
        Loop(
            "facts_sync",
            body["facts_sync"],
            at=facts_sync_times(window, settings.facts_at),
            run_on_start=facts_stale,
        ),
        Loop("codex_health", body["codex_health"], every_s=CODEX_HEALTH_EVERY_S),
        Loop("lease_reclaimer", body["lease_reclaimer"], every_s=LEASE_RECLAIMER_EVERY_S, in_window=False),
        Loop("monitor", body["monitor"], every_s=MONITOR_EVERY_S, in_window=False),
        Loop("lead_load", body["lead_load"], every_s=lead_load_every_s),
        Loop("chat", body["chat"], every_s=settings.chat.every_s if settings.chat else CHAT_EVERY_S),
    ]


def default_housekeeping(
    bodies: Mapping[str, Callable[[], object]] | None = None,
) -> list[tuple[str, Callable[[], object]]]:
    given = dict(bodies or {})
    unknown = set(given) - set(HOUSEKEEPING_STEPS)
    if unknown:
        raise ValueError(f"unknown housekeeping steps: {sorted(unknown)}")

    def noop(name: str) -> Callable[[], object]:
        return lambda: log.debug("housekeeping step=%s placeholder: nothing to do yet", name)

    return [(n, given.get(n) or noop(n)) for n in HOUSEKEEPING_STEPS]
