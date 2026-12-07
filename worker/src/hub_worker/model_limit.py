"""The floor under the model subscription's weekly limit (owner's rule): the worker may call the
model only while more than `HUB_MODEL_WEEKLY_MIN_LEFT_PCT` percent of the WEEKLY limit is left.

The subscription is shared with the owner's own work, so the worker must stop well before the
limit is used up, not when the CLI starts failing. Production sets 33: the owner's floor of 30
plus 3 points for calls already in flight. Unset or 0: the guard is off (no reading, no hold).

Where it is enforced: `LimitGuard.admit()`, called by `model_runner.CodexRunner` immediately
before it starts the model CLI for a prompt. Every model call of the worker goes through that one
place (the job runner's analysis runs, the model health probe, the weekly quality audit and the
quality gate's runs), so nothing can call the model around it. A CodexRunner built without the
shared guard while the floor is on makes its own (`default_guard`), never none.

Readings: the model gate's third request (`limits -m <model>`, deploy/worker/hub_model_gate.py)
runs one tiny no-data call and answers with the subscription's limit windows. The weekly window
is the one with the longest `window_minutes`, and only when that is at least 6 days; shorter
windows (a 5-hour one on some plans) are ignored here: the existing usage-limit pause handles
them. Before a model call the newest reading must be at most `HUB_MODEL_LIMIT_CHECK_S` seconds
(default 300) and at most `HUB_MODEL_LIMIT_CHECK_RUNS` model calls (default 8, counted across
both job slots) old; otherwise a new reading is taken first. One reading at a time: a slot that
needs one while another slot takes it waits for it and uses it.

Rules:
- left = 100 - used_percent of the weekly window. When left <= floor: no model call of any kind
  and no new reading until that window's `resets_at` plus one minute; then a new reading
  decides. Waiting jobs are not failed and no attempt is counted (`RunStatus.HELD`).
- Fail closed: with the guard on and no valid reading (the gate failed, the answer did not
  parse, no weekly window, the saved state could not be read), no model call runs. The reading is
  retried with a back-off: 5 minutes, doubled each time, at most 30; never in a tight loop.
- The newest reading and the guard's state are saved in `sync_state` (lane `analysis`, source
  `model_limit`; the worker role may insert and update that view, as for `facts / bq_day`), so a
  stop survives the morning restart. A stop saved under another floor is not carried over: a
  new reading under the new floor decides (the floor is changed only by the setting).
- One log line when the state changes: running, stopped, resumed, unreadable.

The admin "Resume queue" clears the usage-limit pause only; it does not touch this guard.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import psycopg

from hub_worker.db import bookkeeping
from hub_worker.db.connection import transaction
from hub_worker.logs import get_logger

log = get_logger(__name__)

STATE_LANE = "analysis"
STATE_SOURCE = "model_limit"
WEEK_MIN_MINUTES = 6 * 24 * 60  # the weekly window is at least 6 days long
RESUME_GRACE_S = 60.0  # calls resume one minute after the window resets
RETRY_FIRST_S = 300.0  # an unreadable limit is read again after 5 minutes, doubling
RETRY_MAX_S = 1800.0  # up to 30 minutes
UNREAD_WARN_S = 1800.0  # /healthz warns model_limit_unread after 30 minutes without a reading
_PLAN = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_MAX_WINDOW_MINUTES = 10_000_000
_MAX_EPOCH_S = 100_000_000_000


class LimitUnreadable(Exception):
    """No valid limit reading could be taken (the message is a short code, never CLI text)."""


@dataclass(frozen=True)
class LimitWindow:
    used_percent: float
    window_minutes: int
    resets_at: int  # epoch seconds

    @property
    def left_percent(self) -> float:
        return max(0.0, 100.0 - self.used_percent)


@dataclass(frozen=True)
class LimitReading:
    windows: tuple[LimitWindow, ...]
    plan_type: str | None
    read_at: float  # epoch seconds

    def weekly(self) -> LimitWindow | None:
        """The window with the longest `window_minutes`, when that is at least 6 days; else None.
        Of two windows equally long, the more used one counts."""
        long = [w for w in self.windows if w.window_minutes >= WEEK_MIN_MINUTES]
        if not long:
            return None
        return max(long, key=lambda w: (w.window_minutes, w.used_percent))


def _number(v: object) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _whole(v: object, lo: int, hi: int) -> int | None:
    f = _number(v)
    if f is None or not f.is_integer() or not lo <= f <= hi:
        return None
    return int(f)


def _window(v: object) -> LimitWindow | None:
    if v is None:
        return None
    if not isinstance(v, dict):
        raise LimitUnreadable("bad_window")
    used = _number(v.get("used_percent"))
    minutes = _whole(v.get("window_minutes"), 1, _MAX_WINDOW_MINUTES)
    resets = _whole(v.get("resets_at"), 1, _MAX_EPOCH_S)
    if used is None or not 0.0 <= used <= 100.0 or minutes is None or resets is None:
        raise LimitUnreadable("bad_window")
    return LimitWindow(used, minutes, resets)


def parse_answer(text: str, read_at: float) -> LimitReading:
    """The gate's answer to a limit reading: ONE JSON line {"primary": W|null, "secondary":
    W|null, "plan_type": slug|null}. Checked again here, field by field; anything else raises
    LimitUnreadable (never a guess)."""
    lines = [x for x in (text or "").splitlines() if x.strip()]
    if len(lines) != 1:
        raise LimitUnreadable("not_one_line")
    try:
        obj = json.loads(lines[0])
    except ValueError as e:
        raise LimitUnreadable("not_json") from e
    if not isinstance(obj, dict) or set(obj) != {"primary", "secondary", "plan_type"}:
        raise LimitUnreadable("bad_shape")
    windows = tuple(w for w in (_window(obj["primary"]), _window(obj["secondary"])) if w is not None)
    if not windows:
        raise LimitUnreadable("no_window")
    plan = obj["plan_type"]
    plan = plan if isinstance(plan, str) and _PLAN.fullmatch(plan) else None
    return LimitReading(windows, plan, read_at)


@dataclass(frozen=True)
class Hold:
    """Why no model call may run now, and until when (epoch seconds): `floor` (the weekly limit
    is at or under the floor) or `unread` (no valid reading; the next try is at `until`)."""

    reason: str
    until: float


def _iso(t: float | None) -> str | None:
    return None if t is None else datetime.fromtimestamp(t, UTC).isoformat()


def _epoch(v: object) -> float | None:
    """An ISO time from the stored row; ValueError when it is there but not a time."""
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError("not a time")
    at = datetime.fromisoformat(v)
    if at.tzinfo is None:
        raise ValueError("a time without its offset")
    return at.timestamp()


@dataclass(frozen=True)
class GuardSnapshot:
    """The guard as it stands, for /healthz, `--check` and the stored row. `weekly` is the
    weekly window of the newest reading (or of the saved one after a restart)."""

    on: bool
    floor_pct: float
    weekly: LimitWindow | None
    plan_type: str | None
    read_at: float | None
    stopped_until: float | None
    unread_since: float | None
    retry_at: float | None
    retry_s: float | None
    loaded: bool
    in_window: bool = True

    def stopped(self, now: float) -> bool:
        return self.stopped_until is not None and now < self.stopped_until

    def detail(self) -> dict[str, Any]:
        """The stored form (the sync_state row's detail): numbers, times and the plan slug."""
        w = self.weekly
        return {
            "floor_pct": self.floor_pct,
            "used_pct": None if w is None else round(w.used_percent, 2),
            "left_pct": None if w is None else round(w.left_percent, 2),
            "window_minutes": None if w is None else w.window_minutes,
            "resets_at": None if w is None else _iso(w.resets_at),
            "plan_type": self.plan_type,
            "read_at": _iso(self.read_at),
            "stopped": self.stopped_until is not None,
            "stopped_until": _iso(self.stopped_until),
            "unread_since": _iso(self.unread_since),
            "retry_at": _iso(self.retry_at),
            "retry_s": self.retry_s,
        }


@dataclass(frozen=True)
class StoredState:
    floor_pct: float | None
    weekly: LimitWindow | None
    plan_type: str | None
    read_at: float | None
    stopped_until: float | None
    unread_since: float | None
    retry_at: float | None
    retry_s: float | None


def parse_detail(detail: Mapping[str, Any]) -> StoredState | None:
    """The stored state, or None when nothing was stored yet. A row that is there but whose stop
    or retry times cannot be read raises ValueError: the guard then stays unloaded and no model
    call runs (never a silent restart that could ignore a stop)."""
    if not detail:
        return None
    try:
        floor = _number(detail.get("floor_pct"))
        stopped_until = _epoch(detail.get("stopped_until"))
        if detail.get("stopped") and stopped_until is None:
            raise ValueError("stopped without an end")
        retry_at = _epoch(detail.get("retry_at"))
        retry_s = _number(detail.get("retry_s"))
        unread_since = _epoch(detail.get("unread_since"))
        read_at = _epoch(detail.get("read_at"))
        weekly = None
        used = _number(detail.get("used_pct"))
        minutes = _whole(detail.get("window_minutes"), 1, _MAX_WINDOW_MINUTES)
        resets = _epoch(detail.get("resets_at"))
        if used is not None and minutes is not None and resets is not None and 0 <= used <= 100:
            weekly = LimitWindow(used, minutes, int(resets))
        plan = detail.get("plan_type")
        plan = plan if isinstance(plan, str) and _PLAN.fullmatch(plan) else None
    except (TypeError, ValueError, AttributeError) as e:
        raise ValueError(f"the stored model limit state cannot be read ({type(e).__name__})") from e
    return StoredState(floor, weekly, plan, read_at, stopped_until, unread_since, retry_at, retry_s)


class GuardStore(Protocol):
    def load(self) -> StoredState | None: ...

    def save(self, detail: dict[str, Any]) -> None: ...


class SyncStateGuardStore:
    """The guard's state in `worker.sync_state` (lane `analysis`, source `model_limit`): a view
    the worker role may already insert into and update, shown on the Ops page; no migration. The
    watermark stays null. `read_only`: load only (the quality gate's command writes nothing)."""

    def __init__(self, connect: Callable[[], psycopg.Connection], *, read_only: bool = False) -> None:
        self._connect = connect
        self.read_only = read_only

    def load(self) -> StoredState | None:
        with self._connect() as conn, transaction(conn):
            state = bookkeeping.get_state(conn, STATE_LANE, STATE_SOURCE)
        return parse_detail(state.detail)

    def save(self, detail: dict[str, Any]) -> None:
        if self.read_only:
            return
        with self._connect() as conn, transaction(conn):
            bookkeeping.put_state(conn, STATE_LANE, STATE_SOURCE, watermark=None, detail=detail)


class LimitGuard:
    """The floor guard (see the module text). Thread-safe: `admit` is serialised (one reading at
    a time), `holding` and `snapshot` never wait for a reading. `clock` is epoch seconds."""

    def __init__(
        self,
        floor_pct: float,
        *,
        reader: Callable[[], LimitReading],
        check_s: float = 300.0,
        check_runs: int = 8,
        store: GuardStore | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not 0.0 <= floor_pct <= 100.0:
            raise ValueError("the floor is a percentage from 0 to 100")
        self.floor_pct = float(floor_pct)
        self.check_s = float(check_s)
        self.check_runs = int(check_runs)
        self._reader = reader
        self.store = store
        self._clock = clock
        self._admit_lock = threading.Lock()  # one admit (and so one reading) at a time
        self._lock = threading.Lock()  # the fields below
        self._loaded = store is None
        self._reading: LimitReading | None = None
        self._reading_saved = False  # the reading came from the store: never used to admit a call
        self._runs = 0  # model calls admitted since the newest reading
        self._stopped_until: float | None = None
        self._unread_since: float | None = None
        self._retry_at: float | None = None
        self._retry_s: float | None = None
        self._state = "start"  # start | running | stopped | unreadable (for the log lines)
        self._unsaved = False

    @property
    def on(self) -> bool:
        return self.floor_pct > 0

    # ------------------------------------------------------------ what callers use
    def admit(self) -> Hold | None:
        """Before ONE model call: None when it may run (it is then counted), else the Hold. May
        take a reading first (a tiny model call through the gate)."""
        if not self.on:
            return None
        with self._admit_lock:
            now = self._clock()
            hold = self._hold(now)  # a stop, or the back-off of a failed reading or load
            if hold is not None:
                return hold
            if not self._loaded:
                if not self._load(now):
                    return self._unread_hold()
                hold = self._hold(now)  # a stop saved before the restart
                if hold is not None:
                    return hold
            if self._unsaved:
                self._save()
            with self._lock:
                if self._stopped_until is not None:  # the window has reset: read again
                    self._stopped_until = None
                    self._reading = None
            if self._needs_reading(now):
                if not self._take_reading(now):
                    return self._unread_hold()
                now = self._clock()
            with self._lock:
                weekly = self._reading.weekly() if self._reading is not None else None
            if weekly is None:  # cannot happen after a good reading; fail closed all the same
                self._fail(now, "no_weekly_window")
                return self._unread_hold()
            if weekly.left_percent <= self.floor_pct:
                until = weekly.resets_at + RESUME_GRACE_S
                if until <= now:  # its reset has passed already: read again later, never at once
                    until = now + RETRY_FIRST_S
                with self._lock:
                    self._stopped_until = until
                self._change(
                    "stopped",
                    "model limit: %.1f%% of the weekly limit left, at or under the floor of %g%%; no model "
                    "call until %s",
                    weekly.left_percent, self.floor_pct, _iso(until),
                )  # fmt: skip
                self._save()
                return Hold("floor", until)
            with self._lock:
                self._runs += 1
            return None

    def holding(self, now: float | None = None) -> Hold | None:
        """The current hold without taking a reading or waiting for one: a stop that has not
        ended, or an unreadable limit whose next try is still ahead. None otherwise (the next
        `admit` decides). Used before claiming work, so nothing is fetched for a call that
        cannot run."""
        if not self.on:
            return None
        return self._hold(self._clock() if now is None else now)

    def load(self) -> bool:
        """Read the saved state (at start). True when read (or there is no store)."""
        if not self.on:
            return True
        with self._admit_lock:
            return self._load(self._clock())

    def flush(self) -> None:
        """Save the state again when the last save failed (the monitor loop calls it every
        minute, so a stop is saved even while no call asks). Never waits for a reading."""
        if not self.on or not self._unsaved or not self._admit_lock.acquire(blocking=False):
            return
        try:
            if self._unsaved and self._loaded:
                self._save()
        finally:
            self._admit_lock.release()

    def snapshot(self, *, in_window: bool = True) -> GuardSnapshot:
        with self._lock:
            r = self._reading
            return GuardSnapshot(
                on=self.on,
                floor_pct=self.floor_pct,
                weekly=r.weekly() if r is not None else None,
                plan_type=r.plan_type if r is not None else None,
                read_at=r.read_at if r is not None else None,
                stopped_until=self._stopped_until,
                unread_since=self._unread_since,
                retry_at=self._retry_at,
                retry_s=self._retry_s,
                loaded=self._loaded,
                in_window=in_window,
            )

    # ------------------------------------------------------------ inside admit (lock held)
    def _hold(self, now: float) -> Hold | None:
        with self._lock:
            if self._stopped_until is not None and now < self._stopped_until:
                return Hold("floor", self._stopped_until)
            if self._retry_at is not None and now < self._retry_at:
                return Hold("unread", self._retry_at)
        return None

    def _unread_hold(self) -> Hold:
        with self._lock:
            until = self._retry_at if self._retry_at is not None else self._clock() + RETRY_FIRST_S
            return Hold("unread", until)

    def _needs_reading(self, now: float) -> bool:
        with self._lock:
            r = self._reading
            if r is None or self._reading_saved:
                return True
            age = now - r.read_at
            return age > self.check_s or age < -60 or self._runs >= self.check_runs

    def _take_reading(self, now: float) -> bool:
        try:
            reading = self._reader()
            if reading.weekly() is None:
                raise LimitUnreadable("no_weekly_window")
        except Exception as exc:
            code = str(exc) if isinstance(exc, LimitUnreadable) else type(exc).__name__
            self._fail(now, code)
            return False
        with self._lock:
            self._reading = reading
            self._reading_saved = False
            self._runs = 0
            self._retry_at = None
            self._retry_s = None
            self._unread_since = None
        weekly = reading.weekly()
        assert weekly is not None
        self._change(
            "running",
            "model limit: %.1f%% of the weekly limit left (floor %g%%, resets %s); model calls run",
            weekly.left_percent, self.floor_pct, _iso(weekly.resets_at),
        )  # fmt: skip
        self._save()
        return True

    def _fail(self, now: float, code: str) -> None:
        """No valid reading: no model call until the next try, after the back-off."""
        with self._lock:
            if self._unread_since is None:
                self._unread_since = now
            self._retry_s = _next_retry(self._retry_s)
            self._retry_at = now + self._retry_s
            retry_s = self._retry_s
        self._change(
            "unreadable",
            "model limit: no valid reading (%s); no model call runs; next try in %.0f minutes",
            code, retry_s / 60,
        )  # fmt: skip
        self._save()

    def _load(self, now: float) -> bool:
        if self.store is None:
            with self._lock:
                self._loaded = True
            return True
        try:
            stored = self.store.load()
        except Exception as exc:
            with self._lock:
                if self._unread_since is None:
                    self._unread_since = now
                self._retry_s = _next_retry(self._retry_s)
                self._retry_at = now + self._retry_s
            self._change(
                "unreadable",
                "model limit: the saved state could not be read (%s); no model call runs until it can",
                type(exc).__name__,
            )  # fmt: skip
            return False
        with self._lock:
            self._loaded = True
            self._retry_at = None
            self._retry_s = None
            self._unread_since = None
            if stored is None:
                return True
            if stored.weekly is not None and stored.read_at is not None:
                self._reading = LimitReading((stored.weekly,), stored.plan_type, stored.read_at)
                self._reading_saved = True
            same_floor = stored.floor_pct is not None and math.isclose(stored.floor_pct, self.floor_pct)
            if stored.stopped_until is not None and now < stored.stopped_until and same_floor:
                self._stopped_until = stored.stopped_until
                self._state = "stopped"
            elif stored.retry_at is not None and now < stored.retry_at:
                self._retry_at = stored.retry_at  # an unreadable limit's back-off continues
                self._retry_s = stored.retry_s
                self._unread_since = stored.unread_since
                self._state = "unreadable"
            stopped_until = self._stopped_until
        if stopped_until is not None:
            log.warning("model limit: stopped before the restart; no model call until %s",
                        _iso(stopped_until))  # fmt: skip
        return True

    def _change(self, state: str, msg: str, *args: object) -> None:
        with self._lock:
            before = self._state
            self._state = state
        if before == state:
            return
        if state == "running" and before in ("stopped", "unreadable"):
            msg = msg.replace("model calls run", "model calls resume")
        (log.info if state == "running" else log.warning)(msg, *args)

    def _save(self) -> None:
        if self.store is None:
            return
        detail = self.snapshot().detail()
        try:
            self.store.save(detail)
        except Exception as exc:
            if not self._unsaved:
                log.error("model limit: the state could not be saved (%s); trying again at the next call",
                          type(exc).__name__)  # fmt: skip
            self._unsaved = True
            return
        self._unsaved = False


def _next_retry(last: float | None) -> float:
    """The back-off of an unreadable limit: 5 minutes, then doubled, at most 30."""
    return RETRY_FIRST_S if last is None else min(last * 2, RETRY_MAX_S)


def default_guard(settings: Any, reader: Callable[[], LimitReading]) -> LimitGuard | None:
    """A guard for these settings, without a store, or None when the floor is off."""
    floor = float(getattr(settings, "model_floor_pct", 0.0) or 0.0)
    if floor <= 0:
        return None
    return LimitGuard(
        floor,
        reader=reader,
        check_s=settings.model_limit_check_s,
        check_runs=settings.model_limit_check_runs,
    )


def describe(floor_pct: float, stored: StoredState | None, now: float | None = None) -> str:
    """One line for `--check`: the floor and the saved reading (read only; nothing is called)."""
    now = time.time() if now is None else now
    if floor_pct <= 0:
        head = "model weekly limit floor: off (HUB_MODEL_WEEKLY_MIN_LEFT_PCT unset or 0)"
    else:
        head = f"model weekly limit floor: {floor_pct:g}% left (HUB_MODEL_WEEKLY_MIN_LEFT_PCT)"
    if stored is None:
        return f"{head}; no reading saved yet"
    parts = [head]
    w = stored.weekly
    if w is not None:
        parts.append(
            f"saved reading {w.left_percent:.1f}% left ({w.used_percent:.1f}% used) of the "
            f"{w.window_minutes}-minute window, resets {_iso(w.resets_at)}, read {_iso(stored.read_at)}"
        )
    else:
        parts.append("no valid reading saved")
    if stored.stopped_until is not None and now < stored.stopped_until:
        parts.append(f"model calls STOPPED until {_iso(stored.stopped_until)}")
    elif stored.retry_at is not None and now < stored.retry_at:
        parts.append(f"no valid reading since {_iso(stored.unread_since)}; next try {_iso(stored.retry_at)}")
    return "; ".join(parts)
