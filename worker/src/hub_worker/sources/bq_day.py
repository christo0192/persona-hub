"""The long-running worker's BigQuery day account: one count, per calendar day in IST, of every
BigQuery read the worker makes, kept across a restart.

The key that reads BigQuery is shared with other tools, so a runaway day must be impossible. Two
allowances live inside the one account, so one kind of read cannot starve the other:

- `facts`: the facts sync's queries (`HUB_BQ_DAY_MAX_BYTES`);
- `transcripts`: every transcript read: the 5-minute detect poll, the job runner's text
  fetches, the nightly late-transcript sweep and the weekly quality audit's fetches
  (`HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES`);
- `chat` (only in a worker with the lead chat's transcripts on): the lead chat's transcript fills
  (`HUB_BQ_CHAT_DAY_MAX_BYTES`, which may be 0: no fills). Counted only there, so a chat read can
  never take bytes from the analysis or the polls, and a refused chat read touches nothing else.
  A stored day without a `chat` block (an older row) reads as 0 used.
- `archive` (only in an account given its limit): the read-back queries of the warehouse
  archive (`HUB_BQ_DAY_ARCHIVE_MAX_BYTES`, hub_worker.archive.reader), counted only there in the
  same way as chat's.
- `lookup` (only in a worker with HUB_LEAD_LOAD on): the reads of a lead a person asked to load
  again (sync.lead_load; `HUB_BQ_DAY_LOOKUP_MAX_BYTES`), counted only there, so a load can never
  take a byte of the facts runs' allowance, and a refused load touches nothing else.

Rules:
- Every query is dry-run first; a query that would take its allowance past the limit, or any
  query once the allowance is used up, is refused (`TotalBytesCapExceeded`, with `resets_at`,
  the next 00:00 IST). Once a read of one kind has been refused for the day's allowance, that
  kind is spent until midnight IST: every later read of it is refused without a dry run.
- The poll reserve: a transcript text fetch (the job runner's, the audit's) must leave
  `HUB_BQ_POLL_RESERVE_BYTES` of the transcripts allowance for the detect polls and the nightly
  sweep, which may use it. A text fetch that would not is refused (`PollReserveRefusal`, with
  `resets_at`) WITHOUT marking the kind spent, and from then on every text fetch of that IST day
  is refused without a dry run (kept in memory; one log line per day says so).
- The facts reserve works the same way on the `facts` allowance: a calls refresh (sync.calls_refresh)
  must leave HUB_CALLS_REFRESH_RUN_RESERVE_BYTES for every fixed facts run still due today and one
  more; one that would not is refused without marking the allowance spent, so the fixed facts runs
  (which keep nothing) go on, and calls refreshes stop until midnight IST.
- While a query runs, its dry-run bytes are held against the allowance, so two threads cannot
  both take the last gap. When it ends, what BigQuery billed (or processed, if larger) counts.
- The count survives a restart: after every query that used bytes (and after a refusal) the day
  is saved to `sync_state` (lane `facts`, source `bq_day`), and a process reads it at start. A
  stored count of an earlier day is ignored (a new day starts at zero).
- Fail closed: until the day has been read, or after a save failed, no BigQuery read runs
  (`DayAccountUnavailable`); each later read tries again first. `/healthz` warns
  `bq_day_unsaved` meanwhile.

One-shot commands (`--backfill-facts`, the data checks, `analysis_import pull-leads`, the
quality gate) do not use the account: they keep their own total per process.

Only one worker process holds the single-instance lock at a time (the daytime loops or the
nightly housekeeping), so one process writes the row at a time; within the process every read
goes through one `DayAccount`, which is thread-safe.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, Protocol

import psycopg

from hub_worker.db import bookkeeping
from hub_worker.db.connection import transaction
from hub_worker.logs import get_logger
from hub_worker.sources.bq_runner import DayAccountUnavailable, PollReserveRefusal, TotalBytesCapExceeded
from hub_worker.workdays import IST

log = get_logger(__name__)

FACTS = "facts"
TRANSCRIPTS = "transcripts"
CHAT = "chat"
ARCHIVE = "archive"
LOOKUP = "lookup"
KINDS = (FACTS, TRANSCRIPTS)  # every account has these two
# an account may add chat's, the archive's and the lead loads' allowance
ALL_KINDS = (FACTS, TRANSCRIPTS, CHAT, ARCHIVE, LOOKUP)
SETTING = {
    FACTS: "HUB_BQ_DAY_MAX_BYTES",
    TRANSCRIPTS: "HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES",
    CHAT: "HUB_BQ_CHAT_DAY_MAX_BYTES",
    ARCHIVE: "HUB_BQ_DAY_ARCHIVE_MAX_BYTES",
    LOOKUP: "HUB_BQ_DAY_LOOKUP_MAX_BYTES",
}
# where the day is kept: an existing row type the worker may insert and update (worker.sync_state)
STATE_LANE = "facts"
STATE_SOURCE = "bq_day"
# /healthz warns bq_day_high at this share of either allowance
HIGH_SHARE = 0.8
GB = 1_000_000_000


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class StoredDay:
    """What the store holds: the day and, per kind, the bytes used and whether it was spent."""

    day: date
    used: Mapping[str, int]
    spent: Mapping[str, bool]


@dataclass(frozen=True)
class DaySnapshot:
    """The account as it stands: the day (IST), per kind the bytes used, the limit and whether
    it is spent (used up, or a read of it was refused today); `loaded`: the day was read from the
    store; `unsaved`: the last save failed. Either problem stops BigQuery reads."""

    day: date
    used: Mapping[str, int]
    limits: Mapping[str, int]
    spent: Mapping[str, bool]
    loaded: bool = True
    unsaved: bool = False

    def share(self, kind: str) -> float:
        limit = self.limits[kind]
        return self.used[kind] / limit if limit > 0 else 1.0

    @property
    def kinds(self) -> tuple[str, ...]:
        return tuple(k for k in ALL_KINDS if k in self.limits)

    @property
    def stopped(self) -> bool:
        """No BigQuery read runs: the day could not be read or saved."""
        return self.unsaved or not self.loaded

    def detail(self) -> dict[str, Any]:
        """The stored form (the sync_state row's detail): numbers and the day only."""
        return {
            "day": self.day.isoformat(),
            "zone": "IST",
            **{
                k: {
                    "used_bytes": int(self.used[k]),
                    "limit_bytes": int(self.limits[k]),
                    "spent": bool(self.spent[k]),
                }
                for k in self.kinds
            },
        }


def parse_detail(detail: Mapping[str, Any]) -> StoredDay | None:
    """The stored day, or None when nothing was stored yet. A row that is there but cannot be
    read raises ValueError: the account then stays unread and reads stay stopped (never a
    silent restart of the count at zero)."""
    if not detail:
        return None
    try:
        day = date.fromisoformat(str(detail["day"]))
        used: dict[str, int] = {}
        spent: dict[str, bool] = {}
        for k in (*KINDS, *(x for x in ALL_KINDS if x not in KINDS and x in detail)):
            part = detail.get(k) or {}
            value = part.get("used_bytes", 0)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"bad used_bytes for {k}")
            used[k] = value
            spent[k] = bool(part.get("spent", False))
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise ValueError(f"the stored BigQuery day cannot be read ({type(e).__name__})") from e
    return StoredDay(day, used, spent)


class AccountStore(Protocol):
    def load(self) -> StoredDay | None: ...

    def save(self, snapshot: DaySnapshot) -> None: ...


class SyncStateStore:
    """The day in `worker.sync_state` (lane `facts`, source `bq_day`): a table the worker role may
    already insert into and update, one row per lane and source, shown on the Ops page with the
    other rows; no new table or migration. The watermark stays null (the day is in the detail)."""

    def __init__(self, connect: Callable[[], psycopg.Connection]) -> None:
        self._connect = connect

    def load(self) -> StoredDay | None:
        with self._connect() as conn, transaction(conn):
            state = bookkeeping.get_state(conn, STATE_LANE, STATE_SOURCE)
        return parse_detail(state.detail)

    def save(self, snapshot: DaySnapshot) -> None:
        with self._connect() as conn, transaction(conn):
            bookkeeping.put_state(conn, STATE_LANE, STATE_SOURCE, watermark=None, detail=snapshot.detail())


class DayAccount:
    """The day account (see the module text). Thread-safe; `clock` is injected for tests."""

    def __init__(
        self,
        limits: Mapping[str, int],
        store: AccountStore | None = None,
        *,
        zone: tzinfo = IST,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if not set(KINDS) <= set(limits) <= set(ALL_KINDS) or any(int(limits[k]) <= 0 for k in KINDS):
            raise ValueError(f"a day account needs a positive limit for each of {', '.join(KINDS)}")
        if any(int(limits[k]) < 0 for k in limits):
            raise ValueError("a day account's limits may not be negative")
        self.kinds = tuple(k for k in ALL_KINDS if k in limits)
        self._limits = {k: int(limits[k]) for k in self.kinds}
        self.store = store
        self.zone = zone
        self._clock = clock
        self._lock = threading.Lock()  # the figures
        self._save_lock = threading.Lock()  # one save at a time, always of the latest figures
        self._day = self._now_day()
        self._used = dict.fromkeys(self.kinds, 0)
        self._reserved = dict.fromkeys(self.kinds, 0)
        self._spent = dict.fromkeys(self.kinds, False)
        # the day a read that keeps the poll reserve was refused (in memory only: such reads stop
        # for the rest of that day), and the day that was last logged
        self._keep_stopped: dict[str, date | None] = dict.fromkeys(self.kinds, None)
        self._keep_logged: dict[str, date | None] = dict.fromkeys(self.kinds, None)
        self._loaded = store is None
        self._unsaved = False

    # ------------------------------------------------------------ the day
    def _now_day(self) -> date:
        return self._clock().astimezone(self.zone).date()

    def _roll(self) -> date:
        """The current day; a new day starts every count again. Call with `_lock` held."""
        today = self._now_day()
        if today != self._day:
            self._day = today
            self._used = dict.fromkeys(self.kinds, 0)
            self._spent = dict.fromkeys(self.kinds, False)
            # holds of queries still running are kept: they end with release or settle
        return today

    def resets_at(self, day: date) -> datetime:
        nxt = day + timedelta(days=1)
        return datetime(nxt.year, nxt.month, nxt.day, tzinfo=self.zone)

    def _zone_name(self, day: date) -> str:
        return self.zone.tzname(datetime(day.year, day.month, day.day)) or str(self.zone)

    # ------------------------------------------------------------ figures
    def limit(self, kind: str) -> int:
        return self._limits[kind]

    def used(self, kind: str) -> int:
        with self._lock:
            self._roll()
            return self._used[kind]

    def snapshot(self) -> DaySnapshot:
        with self._lock:
            day = self._roll()
            return DaySnapshot(
                day=day,
                used=dict(self._used),
                limits=dict(self._limits),
                spent={k: self._spent[k] or self._used[k] >= self._limits[k] for k in self.kinds},
                loaded=self._loaded,
                unsaved=self._unsaved,
            )

    # ------------------------------------------------------------ the store
    def load(self) -> bool:
        """Read today's figures from the store (at start, and before a read while unread). True
        when read (or there is no store). Never lowers what this process already counted."""
        if self.store is None:
            with self._lock:
                self._loaded = True
            return True
        try:
            stored = self.store.load()
        except Exception as exc:
            log.error(
                "BigQuery day account: could not be read (%s); no BigQuery read runs until it can",
                type(exc).__name__,
            )
            return False
        with self._lock:
            today = self._roll()
            if stored is not None and stored.day == today:
                for k in self.kinds:
                    self._used[k] = max(self._used[k], int(stored.used.get(k, 0)))
                    self._spent[k] = self._spent[k] or bool(stored.spent.get(k, False))
            self._loaded = True
        return True

    def _save(self) -> bool:
        """Save the latest figures. On failure the account is unsaved and reads stop until a
        later save succeeds. Never saves before the day was read (that would overwrite a
        stored count with a smaller one)."""
        if self.store is None:
            return True
        with self._save_lock:
            snap = self.snapshot()
            if not snap.loaded:
                return False
            try:
                self.store.save(snap)
            except Exception as exc:
                with self._lock:
                    first = not self._unsaved
                    self._unsaved = True
                if first:
                    log.error(
                        "BigQuery day account: could not be saved (%s); no BigQuery read runs until it is",
                        type(exc).__name__,
                    )
                return False
            with self._lock:
                was = self._unsaved
                self._unsaved = False
            if was:
                log.warning("BigQuery day account: saved again; BigQuery reads resume")
            return True

    def _ready(self) -> None:
        """Fail closed: the day must have been read and the last figures saved."""
        with self._lock:
            loaded, unsaved = self._loaded, self._unsaved
        if not loaded and not self.load():
            raise DayAccountUnavailable(
                "the BigQuery day account could not be read; no BigQuery read runs until it can"
            )
        if unsaved and not self._save():
            raise DayAccountUnavailable(
                "the BigQuery day account could not be saved; no BigQuery read runs until it can"
            )

    # ------------------------------------------------------------ what the runner calls
    def _refusal(self, kind: str, day: date, text: str) -> TotalBytesCapExceeded:
        nxt = day + timedelta(days=1)
        return TotalBytesCapExceeded(
            f"{text} the day's {kind} allowance of {self._limits[kind]} ({SETTING[kind]}); {kind} reads "
            f"stop until 00:00 {self._zone_name(nxt)} on {nxt.isoformat()}",
            resets_at=self.resets_at(day),
        )

    def _keep_refusal(self, kind: str, day: date, name: str, keep: int, text: str) -> PollReserveRefusal:
        """A read that must leave `keep` bytes found no room above it: such reads stop for the
        rest of the day (one log line per day says so); the allowance is NOT marked spent, so
        the reads that may use the reserve go on (transcripts: detect polls and the sweep; facts:
        the fixed facts runs). Call with `_lock` held."""
        self._keep_stopped[kind] = day
        nxt = day + timedelta(days=1)
        if kind == FACTS:
            if self._keep_logged[kind] != day:
                self._keep_logged[kind] = day
                log.warning(
                    "BigQuery day account: a calls refresh would leave less than the reserve of %s for "
                    "today's remaining facts runs (HUB_CALLS_REFRESH_RUN_RESERVE_BYTES; %s of %s of the "
                    "facts allowance used today); calls refreshes wait until 00:00 IST, the facts runs go on",
                    gb(keep), gb(self._used[kind]), gb(self._limits[kind]),
                )  # fmt: skip
            return PollReserveRefusal(
                f"{name}: {text} the reserve of {keep} for today's remaining facts runs "
                f"(HUB_CALLS_REFRESH_RUN_RESERVE_BYTES) of the day's {kind} allowance of "
                f"{self._limits[kind]}; calls refreshes stop until 00:00 {self._zone_name(nxt)} on "
                f"{nxt.isoformat()}, the facts runs go on",
                resets_at=self.resets_at(day),
            )
        if self._keep_logged[kind] != day:
            self._keep_logged[kind] = day
            log.warning(
                "BigQuery day account: a text fetch would leave less than the poll reserve of %s of the "
                "day's %s allowance (HUB_BQ_POLL_RESERVE_BYTES; %s of %s used today); text fetches wait "
                "until 00:00 IST, detect polls and the sweep go on",
                gb(keep), kind, gb(self._used[kind]), gb(self._limits[kind]),
            )  # fmt: skip
        return PollReserveRefusal(
            f"{name}: {text} the poll reserve of {keep} (HUB_BQ_POLL_RESERVE_BYTES) of the day's {kind} "
            f"allowance of {self._limits[kind]}; text fetches stop until 00:00 {self._zone_name(nxt)} on "
            f"{nxt.isoformat()}",
            resets_at=self.resets_at(day),
        )

    def begin(self, kind: str, name: str, *, keep: int = 0) -> None:
        """Before the dry run: refuse when the account is unread or unsaved, or the kind is
        spent today (then no dry run is made). With `keep` (bytes the read must leave of the
        allowance: the poll reserve of text fetches) also when no room is left above it, or such
        a read was already refused today (`PollReserveRefusal`, the kind stays unspent)."""
        self._ready()
        with self._lock:
            day = self._roll()
            used = self._used[kind]
            if not (self._spent[kind] or used >= self._limits[kind]):
                if keep > 0 and (self._keep_stopped[kind] == day or used >= self._limits[kind] - keep):
                    raise self._keep_refusal(
                        kind, day, name, keep, f"today has used {used} bytes; that leaves less than"
                    )
                return
            newly = not self._spent[kind]
            self._spent[kind] = True
            exc = self._refusal(kind, day, f"{name}: today has used {used} bytes of")
        if newly:
            self._save()
        raise exc

    def room(self, kind: str, *, keep: int = 0) -> int:
        """Bytes a read may still take now: the allowance left above `keep`, after the bytes
        used today and the holds of running queries (0 when spent, or when a read that keeps
        `keep` was refused today)."""
        with self._lock:
            day = self._roll()
            if self._spent[kind] or (keep > 0 and self._keep_stopped[kind] == day):
                return 0
            return max(0, self._limits[kind] - max(0, keep) - self._used[kind] - self._reserved[kind])

    def admit(self, kind: str, name: str, dry_bytes: int, *, reserve: bool, keep: int = 0) -> None:
        """After the dry run: refuse when the query would take the allowance past its limit
        (counting the holds of queries still running), or, with `keep`, past the limit less
        `keep` (`PollReserveRefusal`: the kind is not marked spent); else, with `reserve`, hold
        its bytes."""
        with self._lock:
            day = self._roll()
            used, held = self._used[kind], self._reserved[kind]
            if keep > 0 and used + held + dry_bytes > self._limits[kind] - keep:
                raise self._keep_refusal(
                    kind, day, name, keep,
                    f"the dry run says {dry_bytes} bytes; with {used} used today and {held} held by running "
                    "queries that leaves less than",
                )  # fmt: skip
            if used + held + dry_bytes <= self._limits[kind]:
                if reserve:
                    self._reserved[kind] = held + dry_bytes
                return
            newly = not self._spent[kind]
            self._spent[kind] = True
            exc = self._refusal(
                kind, day, f"{name}: the dry run says {dry_bytes} bytes; with {used} used today and "
                f"{held} held by running queries that passes"
            )  # fmt: skip
        if newly:
            self._save()
        raise exc

    def settle(self, kind: str, reserved: int, used: int) -> None:
        """A query ended: drop its hold, count what it used, and save."""
        with self._lock:
            self._roll()
            self._reserved[kind] = max(0, self._reserved[kind] - reserved)
            self._used[kind] += max(0, used)
        self._save()

    def release(self, kind: str, reserved: int) -> None:
        """A query failed before it was billed: drop its hold."""
        with self._lock:
            self._reserved[kind] = max(0, self._reserved[kind] - reserved)


def gb(n: int) -> str:
    return f"{n / GB:.3f} GB"


def describe(snap: DaySnapshot) -> str:
    """One line for `--check` and the log: the day, each allowance and today's bytes."""
    parts = [
        f"{k} {gb(snap.used[k])} of {gb(snap.limits[k])} ({SETTING[k]})" + (" SPENT" if snap.spent[k] else "")
        for k in snap.kinds
    ]
    state = "" if not snap.stopped else "; reads STOPPED (the day could not be read or saved)"
    return f"BigQuery day {snap.day.isoformat()} (IST): " + "; ".join(parts) + state
