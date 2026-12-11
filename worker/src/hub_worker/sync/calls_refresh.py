"""The calls refresh: a calls-only read on demand, inside the transcript poll's tick.

A transcript can become an analysis job only once its call row exists, and the fixed facts runs
(HUB_FACTS_AT) are the only regular writers of call rows. When a fresh transcript waits for its call
row (`pending_lead` / `call_not_loaded`), this reads the calls only (the same query and window as a
fixed run: from the calls watermark minus HUB_FACTS_OVERLAP_D), writes them with the fixed run's own
writers (`sync.facts.write_calls_only`, limits below), and re-decides that lead's open transcripts
at once (`sync.poller.recheck_leads`). HUB_CALLS_REFRESH_MIN=0 (the default) switches it off:
nothing is read or written, not even its state row.

Each poll tick decides with `plan()` (pure), the first rule that applies winning:
1. off (HUB_CALLS_REFRESH_MIN 0): nothing happens;
2. a new IST day resets the day's counters and the stop for the day, then the rules go on;
3. `stopped_for_today`: a read was refused earlier today (the reserve or the facts allowance);
4. `backoff`: after failed reads, 15, 30, then 60 minutes after 1, 2, 3 or more failures in a row;
   the first success resets it;
5. `no_calls_watermark`: no fixed facts run has stored a calls watermark yet;
6. `nothing_resolvable`: no waiting transcript can be helped. A `call_not_loaded` row counts while
   fewer than two successful calls reads (the last two fixed facts runs that ended ok and the last
   two successful refreshes, by start time) started after it was first seen, and its source call
   time is unknown or at most 24 hours old (`CALL_MAX_AGE`, well inside the read window). So every
   waiting transcript triggers at most two reads: unanswered dials, which never get a call row, and
   old or mis-dated transcripts cannot keep it firing;
7. `gap`: less than the current gap since the last attempt (a refresh's, failed ones included, or
   a fixed run's start). The gap is HUB_CALLS_REFRESH_MIN; after a read that resolved none of the
   rows resolvable when it started it is twice that, capped at 60 minutes (never below the
   setting); a read that resolves at least one row sets it back;
8. `fixed_run_soon`: a fixed facts time today (IST, before HUB_WORK_STOP) is at most
   HUB_CALLS_REFRESH_MIN minutes away, or the latest one that passed is pending: no facts run covers
   it yet (its run, the start-up catch-up or a retry is still to come or under way). A run covers a
   time when it started after the previous fixed time and no earlier than 5 minutes before it (the
   scheduler's clock and the database's may differ, `SLOT_EARLY`). A time stays pending for at most
   30 minutes (`SLOT_WAIT_MAX`); after that it no longer blocks a read or adds to the reserve, and
   one info line says its fixed run has not started;
9. `day_reads_cap`: HUB_CALLS_REFRESH_DAY_MAX_READS reads made today (IST);
10. `allowance_low`: the facts allowance left above the reserve is below the bytes the read is
    expected to take (the last read's bytes, 1.2 GB before the first). The reserve is one run's
    reserve for every fixed facts time still due today (later today, plus a pending one as in
    rule 8) and one more. One run's reserve is the median of the bytes billed by the last three
    facts runs that ended ok (`sync_run.rows`, `bq.bytes_billed`, of those that record it), never
    below HUB_CALLS_REFRESH_RUN_RESERVE_BYTES nor above twice it, so one heavy run cannot hold the
    refresh back; the setting when none is recorded;
11. otherwise one read.
At start, with the refresh on, the service refuses to start when HUB_FACTS_OVERLAP_D does not reach
past `CALL_MAX_AGE` (`check_settings`). Without the BigQuery day account, or when (fixed facts
times + 1) x HUB_CALLS_REFRESH_RUN_RESERVE_BYTES is not below the day's facts allowance, the refresh
stays off for that process with one error line naming the settings and the numbers, and the rest
of the worker starts normally (`why_not_started`).

The attempt is on record before a byte is spent: its start and today's read count are written to
the state row first (status `reading`), and without that write there is no read
(`state_unavailable`). The refresher also keeps the last detail it wrote or meant to write in
memory and decides from the later (or larger) of the stored and the remembered last attempt,
reads today, successful read starts, backoff, stop for the day and gap, so a state write that fails
after a read can neither bring the next read closer than the gap or past the day's cap, nor lose a
backoff.

The read: when no leads read ran in this process, the India ids are primed with the stored ones
whose lead is stored and not removed (`worker.india_lead_id` and `worker.lead`), so the calls query
never scans the leads view as well. The query runs on the facts allowance with `keep` set to the
reserve, so the day account refuses it, WITHOUT marking the facts allowance spent, rather than let
it cut into the fixed runs' reserve, and with a timeout (`READ_TIMEOUT_S`) so a hung query cannot
hold the facts lock. Its query statistics are taken at once, so a fixed run's `sync_run` row counts
only its own queries. The write is one transaction: calls of stored leads that are not removed
(others are counted as `calls_unknown_lead` and left to the fixed runs); with the dials on and
HUB_CALLS_REFRESH_DIALS on, the dials of the window, rebuilt only for the leads the query was
restricted to (a stored lead outside them keeps its dials; when the restriction is not known only
the leads with dials in the read are rebuilt); then the calls watermark, which never moves back.
Leads, people, pods, India ids and activity are left to the fixed runs; a transcript of a lead not
yet stored waits for them (counted as `waiting.lead`). The re-decision is the poll's own, with no
retry counted.

Beside the fixed run: the service holds one lock for both, so they never overlap (a refresh skips
as `fixed_run_running`; a fixed run waits, beating its heartbeat for at most the longest stage,
`sync.beat.STAGE_MAX_S`, then letting it go stale, and gives up when the worker stops). No
`sync_run` row is written, so the freshness line, the start-up catch-up and the Ops facts status
still describe the fixed runs only.

Failures never leave the poll tick:
- a BigQuery or database error (the write rolls back, the watermark stays): `failed`, with the
  backoff above;
- refused for the reserve (`PollReserveRefusal`) or a spent facts allowance: `refused`, no more
  reads until the allowance resets (the next 00:00 IST; one warning a day);
- the day account cannot be read or saved: skipped (`day_account_unavailable`), tried next tick;
- the attempt cannot be put on record: skipped (`state_unavailable`), no read;
- the state row cannot be written after a read: one warning; the remembered detail holds the
  throttle until a write succeeds.
A state row that is not of the expected shape is read as empty and rewritten by the next attempt.

State: one `sync_state` row (lane `analysis`, source `calls_refresh`). Its watermark is the newest
call start the last successful read returned; its detail (fixed shape, counts and times only) holds
the last attempt, the last two successful read starts, the gap, the backoff, the stop for the day,
the waiting counts, the last read's figures and today's counters. It is written before and after
every read (ok, failed or refused); skips are counted in memory and written with the next write, or
at most every 30 minutes when only skips happen. Logs carry counts only, never a lead's data.
"""

from __future__ import annotations

import copy
import statistics
import time as clock
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Any

import psycopg

from hub_worker.config import ConfigError
from hub_worker.db import bookkeeping
from hub_worker.db.connection import DEFAULT_TIMEOUTS, Timeouts, transaction
from hub_worker.logs import get_logger
from hub_worker.sources.bq_runner import DayAccountUnavailable, TotalBytesCapExceeded
from hub_worker.sources.facts import dials_on
from hub_worker.sync import facts as facts_sync
from hub_worker.sync import poller
from hub_worker.sync.beat import Beater, as_beater
from hub_worker.sync.settings import CallsRefreshSettings, FactsSettings, PollerSettings
from hub_worker.workdays import IST

log = get_logger(__name__)

LANE = "analysis"
SOURCE = "calls_refresh"
QUERY_NAME = "calls_refresh"
DETAIL_VERSION = 1

# a waiting transcript whose source call time is older than this is not a lag problem: it never
# triggers a read (must stay inside the read window, HUB_FACTS_OVERLAP_D)
CALL_MAX_AGE = timedelta(hours=24)
# successful calls reads after a transcript was first seen, after which it no longer triggers one
READS_PER_TRANSCRIPT = 2
# the longest gap after reads that resolved nothing, and the longest failure backoff, in minutes
GAP_CAP_MIN = 60
# failure backoff, in minutes, after 1, 2, 3 or more failures in a row
BACKOFF_MIN = (15, 30, GAP_CAP_MIN)
# the bytes a read is expected to take before the first one measured
EXPECTED_BYTES_FIRST = 1_200_000_000
# skips alone are written at most this often
SKIP_FLUSH = timedelta(minutes=30)
# the most the calls query (its dry run and its run, each) may take: a calls read takes well under
# a minute, so ten minutes only cuts a hung query, which would otherwise hold the facts lock (and
# so every fixed run) for as long as it hangs; it stays below the longest stage the heartbeat
# helper covers (sync.beat.STAGE_MAX_S) and below the shortest gap
READ_TIMEOUT_S = 600.0
# facts runs whose billed bytes set the reserve per run (their median, between the setting and
# RESERVE_MAX_FACTOR times the setting)
RESERVE_RUNS = 3
RESERVE_MAX_FACTOR = 2
# a facts run that started this long before a fixed time still covers it (clock difference)
SLOT_EARLY = timedelta(minutes=5)
# a fixed time with no run covering it is waited for this long, then no longer blocks the refresh
SLOT_WAIT_MAX = timedelta(minutes=30)

READ = "read"
OFF = "off"
SKIP_REASONS = (
    "gap", "fixed_run_soon", "nothing_resolvable", "fixed_run_running", "allowance_low", "day_reads_cap",
    "backoff", "stopped_for_today", "no_calls_watermark", "day_account_unavailable", "state_unavailable",
)  # fmt: skip
# skip reasons whose start and end are logged
_NOTABLE = ("allowance_low", "day_reads_cap")
_LAST_KEYS = (
    "calls_read", "dials_read", "calls_inserted", "calls_updated", "calls_unknown_lead", "dials_written",
    "dials_overlapping", "resolvable", "resolved", "jobs_created", "bytes",
)  # fmt: skip
_STATUSES = ("reading", "ok", "failed", "refused", "skipped")
_TODAY_KEYS = ("reads", "ok", "failed", "refused", "bytes", "calls_inserted", "jobs_created")


def check_settings(settings: CallsRefreshSettings, facts: FactsSettings) -> None:
    """At start, with the refresh on: the call age it looks back on must stay inside the read
    window (HUB_FACTS_OVERLAP_D); a bad setting stops the start."""
    if not settings.on:
        return
    if facts.overlap <= CALL_MAX_AGE:
        raise ConfigError(
            "HUB_CALLS_REFRESH_MIN is on, so HUB_FACTS_OVERLAP_D must be more than the "
            f"{int(CALL_MAX_AGE.total_seconds() // 3600)} hours of call age the calls refresh looks at, "
            f"got {facts.overlap.days} days"
        )


def why_not_started(
    settings: CallsRefreshSettings, *, facts_times: Sequence[dtime], facts_allowance: int | None
) -> str | None:
    """Why the refresh, though on, stays off for this process (None: it can run): no BigQuery day
    account (`facts_allowance` None), or the reserve for every fixed facts time and one more leaves
    no room in the day's facts allowance. The rest of the worker starts either way."""
    if not settings.on:
        return None
    if facts_allowance is None:
        return (
            "HUB_CALLS_REFRESH_MIN is on, but there is no BigQuery day account (HUB_BQ_DAY_MAX_BYTES) "
            "to keep the fixed facts runs' reserve"
        )
    times = len(facts_times)
    reserve = (times + 1) * settings.run_reserve_bytes
    if reserve >= facts_allowance:
        # in GB: the log filter masks long digit runs
        return (
            f"HUB_CALLS_REFRESH_MIN is on, but the reserve for {times} fixed facts times and one more "
            f"({times + 1} x HUB_CALLS_REFRESH_RUN_RESERVE_BYTES {settings.run_reserve_bytes / 1e9:.1f} GB "
            f"= {reserve / 1e9:.1f} GB) leaves no room in the day's facts allowance of "
            f"{facts_allowance / 1e9:.1f} GB (HUB_BQ_DAY_MAX_BYTES)"
        )
    return None


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _later(*values: datetime | None) -> datetime | None:
    present = [v for v in values if v is not None]
    return max(present) if present else None


def ist_day(now: datetime) -> date:
    return now.astimezone(IST).date()


def next_midnight(now: datetime) -> datetime:
    """The next 00:00 IST after `now`."""
    return datetime.combine(ist_day(now) + timedelta(days=1), dtime(0), IST)


def _covered(slot: datetime, previous: datetime | None, last_fixed_attempt: datetime | None) -> bool:
    """A facts run covers a fixed time when it started after the previous fixed time and no
    earlier than `SLOT_EARLY` before it (the scheduler's clock and the database's may differ)."""
    if last_fixed_attempt is None or last_fixed_attempt < slot - SLOT_EARLY:
        return False
    return previous is None or last_fixed_attempt > previous


def _slots(
    now: datetime, facts_times: Sequence[dtime], work_stop: dtime, last_fixed_attempt: datetime | None
) -> tuple[list[dtime], dtime | None, dtime | None]:
    """Today's fixed facts times (IST, before the work stop) still ahead of `now`; the latest one
    that passed if no facts run covers it and it passed at most `SLOT_WAIT_MAX` ago (pending: still
    due); and the same if it passed longer ago (overdue: no longer waited for)."""
    local = now.astimezone(IST)
    day = local.date()
    times = sorted(t for t in facts_times if t < work_stop)
    later = [t for t in times if local.time() < t]
    passed = [t for t in times if t <= local.time()]
    if not passed:
        return later, None, None
    slot = datetime.combine(day, passed[-1], IST)
    previous = datetime.combine(day, passed[-2], IST) if len(passed) > 1 else None
    if _covered(slot, previous, last_fixed_attempt):
        return later, None, None
    if local - slot <= SLOT_WAIT_MAX:
        return later, passed[-1], None
    return later, None, passed[-1]


def overdue_slot(
    now: datetime, facts_times: Sequence[dtime], work_stop: dtime, last_fixed_attempt: datetime | None
) -> dtime | None:
    """The latest fixed time that passed more than `SLOT_WAIT_MAX` ago with no facts run covering it."""
    return _slots(now, facts_times, work_stop, last_fixed_attempt)[2]


def due_runs(
    now: datetime, facts_times: Sequence[dtime], work_stop: dtime, last_fixed_attempt: datetime | None = None
) -> int:
    """Fixed facts runs still due today (IST): one per time later than now and before the work
    stop, and one for a pending time (see `_slots`)."""
    later, pending, _ = _slots(now, facts_times, work_stop, last_fixed_attempt)
    return len(later) + (1 if pending is not None else 0)


def next_fixed_in(
    now: datetime, facts_times: Sequence[dtime], work_stop: dtime, last_fixed_attempt: datetime | None = None
) -> timedelta | None:
    """How far away the next fixed facts run today (IST) is: zero while a passed time is pending;
    None when none is left today."""
    later, pending, _ = _slots(now, facts_times, work_stop, last_fixed_attempt)
    if pending is not None:
        return timedelta(0)
    if not later:
        return None
    local = now.astimezone(IST)
    return datetime.combine(local.date(), later[0], IST) - local


def run_reserve(settings: CallsRefreshSettings, billed: Sequence[int] = ()) -> int:
    """One fixed run's reserve: the median of the bytes the last facts runs that ended ok billed
    (`billed`, those that record it), never below the setting nor above twice the setting; the
    setting when none is recorded."""
    measured = sorted(b for b in (_count(x) for x in billed) if b > 0)
    if not measured:
        return settings.run_reserve_bytes
    median = int(statistics.median(measured))
    return min(max(median, settings.run_reserve_bytes), RESERVE_MAX_FACTOR * settings.run_reserve_bytes)


def reserve_bytes(
    per_run: int,
    now: datetime,
    facts_times: Sequence[dtime],
    work_stop: dtime,
    last_fixed_attempt: datetime | None = None,
) -> int:
    """The facts allowance a refresh must leave: one run's reserve for each fixed run still due
    today, and one more (a retry or a catch-up)."""
    return (due_runs(now, facts_times, work_stop, last_fixed_attempt) + 1) * per_run


def backoff_after(failures: int) -> timedelta:
    """The wait after `failures` failed reads in a row (at least 1)."""
    return timedelta(minutes=BACKOFF_MIN[min(max(failures, 1), len(BACKOFF_MIN)) - 1])


def doubled_gap(settings: CallsRefreshSettings) -> int:
    """The gap after a read that resolved nothing: twice the setting, at most GAP_CAP_MIN, never
    below the setting."""
    return max(settings.gap_min, min(2 * settings.gap_min, GAP_CAP_MIN))


def next_gap(settings: CallsRefreshSettings, resolved: int) -> int:
    return settings.gap_min if resolved > 0 else doubled_gap(settings)


def second_ok_read(fixed_ok: Sequence[datetime], refresh_ok: Sequence[datetime]) -> datetime | None:
    """The start of the second newest successful calls read (fixed runs and refreshes together),
    or None when there were fewer than two: a waiting row first seen after it is resolvable."""
    starts = sorted((s for s in (*fixed_ok, *refresh_ok) if s is not None), reverse=True)
    return starts[READS_PER_TRANSCRIPT - 1] if len(starts) >= READS_PER_TRANSCRIPT else None


def is_resolvable(
    first_seen_at: datetime, source_call_at: datetime | None, second_ok: datetime | None, now: datetime
) -> bool:
    """One waiting-for-call row (the rule the waiting-summary SQL applies): fewer than two
    successful reads started after it was first seen, and its call is unknown or recent."""
    return (second_ok is None or first_seen_at > second_ok) and (
        source_call_at is None or source_call_at >= now - CALL_MAX_AGE
    )


def _zero_today() -> dict[str, Any]:
    return {**dict.fromkeys(_TODAY_KEYS, 0), "skips": dict.fromkeys(SKIP_REASONS, 0)}


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _ok_reads(value: Any) -> list[datetime]:
    """The newest two parseable successful read starts of a stored list (anything else: none)."""
    if not isinstance(value, list):
        return []
    parsed = {p for p in (_parse(v) for v in value) if p is not None}
    return sorted(parsed, reverse=True)[:READS_PER_TRANSCRIPT]


def normalise(stored: Any, settings: CallsRefreshSettings, today: date) -> dict[str, Any]:
    """The state row's detail in its full shape (a value that is not an object, or of the wrong
    type inside, is read as empty), with the day's counters and the stop for the day reset when
    the stored day is not `today` (IST)."""
    stored = _mapping(stored)
    new_day = stored.get("day") != today.isoformat()
    waiting = _mapping(stored.get("waiting"))
    last = _mapping(stored.get("last"))
    old_today = _mapping(stored.get("today"))
    today_counts = _zero_today()
    if not new_day:
        for k in _TODAY_KEYS:
            today_counts[k] = _count(old_today.get(k))
        skips = _mapping(old_today.get("skips"))
        today_counts["skips"] = {k: _count(skips.get(k)) for k in SKIP_REASONS}
    gap_now = settings.gap_min
    if _count(stored.get("gap_now_min")) > settings.gap_min:
        gap_now = doubled_gap(settings)
    seconds = last.get("seconds")
    seconds = float(seconds) if isinstance(seconds, int | float) and not isinstance(seconds, bool) else 0.0
    status, skip_reason, error = stored.get("status"), stored.get("skip_reason"), stored.get("error")
    return {
        "v": DETAIL_VERSION,
        "day": today.isoformat(),
        "status": status if isinstance(status, str) and status in _STATUSES else None,
        "skip_reason": skip_reason if isinstance(skip_reason, str) and skip_reason in SKIP_REASONS else None,
        "last_attempt_at": _iso(_parse(stored.get("last_attempt_at"))),
        "last_ok_at": _iso(_parse(stored.get("last_ok_at"))),
        "ok_reads": [_iso(p) for p in _ok_reads(stored.get("ok_reads"))],
        "gap_min": settings.gap_min,
        "gap_now_min": gap_now,
        "failures_in_row": _count(stored.get("failures_in_row")),
        "next_allowed_at": _iso(_parse(stored.get("next_allowed_at"))),
        "stopped_until": None if new_day else _iso(_parse(stored.get("stopped_until"))),
        "error": error if isinstance(error, str) else None,
        "waiting": {k: _count(waiting.get(k)) for k in ("call", "resolvable", "lead")},
        "last": {**{k: _count(last.get(k)) for k in _LAST_KEYS}, "seconds": seconds},
        "today": today_counts,
    }


def merge_details(stored: dict[str, Any], memory: dict[str, Any]) -> dict[str, Any]:
    """Two normalised details of the same day merged so that nothing a read depends on moves
    back: the later last attempt, last success, backoff and stop for the day, the larger of each
    of today's counters, failures in a row and gap, and the newest two successful read starts of
    both. The rest comes from the one with the later last attempt (the stored one on a tie)."""
    sa, ma = _parse(stored["last_attempt_at"]), _parse(memory["last_attempt_at"])
    newer_memory = ma is not None and (sa is None or ma > sa)
    out = copy.deepcopy(memory if newer_memory else stored)
    for key in ("last_attempt_at", "last_ok_at", "next_allowed_at", "stopped_until"):
        out[key] = _iso(_later(_parse(stored[key]), _parse(memory[key])))
    for key in _TODAY_KEYS:
        out["today"][key] = max(stored["today"][key], memory["today"][key])
    for key in SKIP_REASONS:
        out["today"]["skips"][key] = max(stored["today"]["skips"][key], memory["today"]["skips"][key])
    out["failures_in_row"] = max(stored["failures_in_row"], memory["failures_in_row"])
    out["gap_now_min"] = max(stored["gap_now_min"], memory["gap_now_min"])
    out["ok_reads"] = [_iso(p) for p in _ok_reads([*stored["ok_reads"], *memory["ok_reads"]])]
    return out


def expected_bytes(detail: Mapping[str, Any]) -> int:
    """The bytes the next read is expected to take: the last read's, or EXPECTED_BYTES_FIRST
    before one was measured."""
    measured = _count(_mapping(detail.get("last")).get("bytes"))
    return measured if measured > 0 else EXPECTED_BYTES_FIRST


@dataclass(frozen=True)
class Plan:
    outcome: str  # READ, OFF or a skip reason
    detail: dict[str, Any]  # the state row's detail, normalised (and reset on a new day)
    reserve: int = 0
    expected_bytes: int = 0


def plan(
    settings: CallsRefreshSettings,
    *,
    now: datetime,
    stored: Any,
    calls_watermark: datetime | None,
    last_fixed_attempt: datetime | None,
    resolvable: int,
    facts_times: Sequence[dtime],
    work_stop: dtime,
    room: Callable[[int], int] | None,
    fixed_run_bytes: Sequence[int] = (),
) -> Plan:
    """What this tick does (the rules of the module text, in order). Pure. `room(keep)`: the bytes
    the facts allowance can still take above `keep`; None when no day account limits it here.
    `fixed_run_bytes`: the bytes the last facts runs that ended ok billed (see `run_reserve`)."""
    if not settings.on:
        return Plan(OFF, dict(_mapping(stored)))
    detail = normalise(stored, settings, ist_day(now))
    reserve = reserve_bytes(
        run_reserve(settings, fixed_run_bytes), now, facts_times, work_stop, last_fixed_attempt
    )
    expected = expected_bytes(detail)

    def outcome(name: str) -> Plan:
        return Plan(name, detail, reserve, expected)

    stopped = _parse(detail["stopped_until"])
    if stopped is not None and stopped > now:
        return outcome("stopped_for_today")
    allowed = _parse(detail["next_allowed_at"])
    if allowed is not None and allowed > now:
        return outcome("backoff")
    if calls_watermark is None:
        return outcome("no_calls_watermark")
    if resolvable <= 0:
        return outcome("nothing_resolvable")
    last_attempt = _later(_parse(detail["last_attempt_at"]), last_fixed_attempt)
    if last_attempt is not None and now - last_attempt < timedelta(minutes=detail["gap_now_min"]):
        return outcome("gap")
    soon = next_fixed_in(now, facts_times, work_stop, last_fixed_attempt)
    if soon is not None and soon <= timedelta(minutes=settings.gap_min):
        return outcome("fixed_run_soon")
    if detail["today"]["reads"] >= settings.day_max_reads:
        return outcome("day_reads_cap")
    if room is not None and room(reserve) < expected:
        return outcome("allowance_low")
    return outcome(READ)


# ---------------------------------------------------------------------------
# Database side
# ---------------------------------------------------------------------------

_FIXED_OK = """
select started_at from worker.sync_run
 where lane = 'facts' and status = 'ok'
 order by started_at desc limit 2
"""

_STATE = "select detail from worker.sync_state where lane = %s and source = %s"

_FIXED_ATTEMPT = "select max(started_at) from worker.sync_run where lane = 'facts'"

# the most bytes one of the last facts runs that ended ok billed (0: none recorded)
# the bytes the last facts runs that ended ok billed (those that record it)
_FIXED_BYTES = f"""
select (s.rows -> 'bq' ->> 'bytes_billed')::numeric::bigint
  from (select rows from worker.sync_run
         where lane = 'facts' and status = 'ok'
         order by started_at desc limit {RESERVE_RUNS}) as s
 where jsonb_typeof(s.rows -> 'bq' -> 'bytes_billed') = 'number'
"""

_RESOLVABLE = """
reason = 'call_not_loaded'
and (%(second_ok_read)s::timestamptz is null or first_seen_at > %(second_ok_read)s)
and (source_call_at is null or source_call_at >= %(oldest)s)
"""

_WAITING = f"""
select
  count(*) filter (where reason = 'call_not_loaded'),
  count(*) filter (where reason in ('lead_not_loaded', 'unknown_lead')),
  count(*) filter (where {_RESOLVABLE})
from worker.transcript_seen
where state = 'pending_lead'
"""

_RESOLVABLE_KEYS = f"""
select call_id, transcript_id from worker.transcript_seen
 where state = 'pending_lead' and {_RESOLVABLE}
"""

# of the rows resolvable before a read, those no longer waiting for their call
_RESOLVED = """
select count(*) from worker.transcript_seen
 where (call_id, transcript_id) in (select u.c, u.t from unnest(%s::text[], %s::text[]) as u (c, t))
   and reason is distinct from 'call_not_loaded'
"""

# the India ids a refresh's calls query is primed with: stored, of a stored lead not removed
_INDIA_IDS = """
select i.lead_id from worker.india_lead_id i
  join worker.lead l on l.lead_id = i.lead_id
 where l.removed_at is null
"""


@dataclass(frozen=True)
class View:
    """What one tick reads before it decides."""

    now: datetime
    stored: dict[str, Any]  # normalised, merged with the remembered detail
    calls_watermark: datetime | None
    fixed_ok: list[datetime]
    last_fixed_attempt: datetime | None
    fixed_run_bytes: tuple[int, ...]
    second_ok_read: datetime | None
    waiting_call: int
    waiting_lead: int
    resolvable: int


@dataclass
class RefreshReport:
    """One tick: its outcome (READ is reported as ok, failed or refused) and the read's figures."""

    outcome: str
    calls_read: int = 0
    dials_read: int = 0
    calls_inserted: int = 0
    calls_updated: int = 0
    calls_unknown_lead: int = 0
    dials_written: int = 0
    dials_overlapping: int = 0
    resolvable: int = 0
    resolved: int = 0
    jobs_created: int = 0
    bytes: int = 0
    seconds: float = 0.0
    error: str | None = None

    def last(self) -> dict[str, Any]:
        return {**{k: int(getattr(self, k)) for k in _LAST_KEYS}, "seconds": round(self.seconds, 3)}


def _bytes_of(stats: Mapping[str, Any] | None) -> int:
    if not stats:
        return 0
    return max(_count(stats.get("bytes_billed")), _count(stats.get("bytes_processed")))


def _code(exc: BaseException) -> str:
    """An error's type and code, for a log line (never its text, which may name a query's rows)."""
    code = getattr(exc, "sqlstate", None) or getattr(exc, "code", None)
    return f"{type(exc).__name__}" + (f" [{code}]" if isinstance(code, str | int) and code else "")


class CallsRefresher:
    """The calls refresh of one worker process (see the module text). The service calls `tick`
    from the poll tick while it holds the facts lock, and `skipped("fixed_run_running")` when a
    fixed run holds it. Not thread-safe: one poll tick at a time."""

    def __init__(
        self,
        connect: Callable[[], psycopg.Connection],
        settings: CallsRefreshSettings,
        facts_settings: FactsSettings,
        poller_settings: PollerSettings,
        *,
        facts_times: Sequence[dtime],
        work_stop: dtime,
        write_timeouts: Timeouts | None = None,
    ) -> None:
        self._connect = connect
        self.settings = settings
        self.facts_settings = facts_settings
        self.poller_settings = poller_settings
        self.facts_times = tuple(facts_times)
        self.work_stop = work_stop
        self.write_timeouts = write_timeouts or Timeouts(
            statement_ms=300_000, lock_ms=30_000, idle_in_transaction_ms=600_000
        )
        # the last detail written or meant to be written (the throttle when a write fails)
        self._memory: dict[str, Any] | None = None
        self._pending: Counter[str] = Counter()
        self._pending_day: date | None = None
        self._last_flush: datetime | None = None
        self._last_outcome: str | None = None
        self._refusal_logged: date | None = None
        self._overdue_logged: tuple[date, dtime] | None = None
        self._bytes_note_logged = False
        self._state_warned = False

    # ------------------------------------------------------------ skips
    def skipped(self, reason: str, now: datetime | None = None) -> None:
        """Count a skip decided outside `tick` (a fixed run holds the lock); written with the next
        state write. Never raises."""
        try:
            self._count_skip(reason, now or datetime.now(IST))
        except Exception:
            log.warning("calls refresh: a skip could not be counted")

    def _count_skip(self, reason: str, now: datetime) -> None:
        day = ist_day(now)
        if self._pending_day != day:
            self._pending.clear()
            self._pending_day = day
        self._pending[reason] += 1

    def _merge_skips(self, detail: dict[str, Any]) -> None:
        if self._pending_day is not None and self._pending_day.isoformat() == detail["day"]:
            skips = detail["today"]["skips"]
            for reason, n in self._pending.items():
                skips[reason] = _count(skips.get(reason)) + n

    # ------------------------------------------------------------ the tick
    def tick(
        self,
        source: Any,
        *,
        room: Callable[[int], int] | None = None,
        beat: Callable[[], None] | Beater | None = None,
        now: datetime | None = None,
    ) -> RefreshReport:
        """One decision and, when due, one read (see the module text). `room(keep)`: the facts
        allowance left above `keep` (None: not limited here). `now`: the time to decide at (tests;
        default the database's)."""
        if not self.settings.on:
            return RefreshReport(OFF)
        beater = as_beater(beat)
        try:
            view = self._read_view(now)
        except Exception as exc:
            log.warning("calls refresh: skipped, its state could not be read (%s)", _code(exc))
            return RefreshReport("failed", error=_code(exc))
        decided = plan(
            self.settings,
            now=view.now,
            stored=view.stored,
            calls_watermark=view.calls_watermark,
            last_fixed_attempt=view.last_fixed_attempt,
            resolvable=view.resolvable,
            facts_times=self.facts_times,
            work_stop=self.work_stop,
            room=room,
            fixed_run_bytes=view.fixed_run_bytes,
        )
        self._log_change(decided)
        self._log_overdue(view)
        if decided.outcome != READ:
            self._skip(view, decided.detail, decided.outcome)
            return RefreshReport(decided.outcome, resolvable=view.resolvable)
        return self._read(source, view, decided, beater)

    def _read_view(self, now: datetime | None) -> View:
        with self._connect() as conn, transaction(conn, DEFAULT_TIMEOUTS):
            db_now = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
            at = now or db_now
            day = ist_day(at)
            # read as stored (any JSON value), not through get_state, which expects an object
            got = conn.execute(_STATE, [LANE, SOURCE]).fetchone()
            stored = normalise(None if got is None else got[0], self.settings, day)
            if self._memory is not None:
                stored = merge_details(stored, normalise(self._memory, self.settings, day))
            watermark = bookkeeping.get_state(conn, facts_sync.LANE, "calls").watermark
            fixed_ok = [r[0] for r in conn.execute(_FIXED_OK).fetchall()]
            attempt = conn.execute(_FIXED_ATTEMPT).fetchone()[0]  # type: ignore[index]
            fixed_bytes = tuple(int(r[0]) for r in conn.execute(_FIXED_BYTES).fetchall() if r[0] is not None)
            second = second_ok_read(fixed_ok, [p for p in (_parse(v) for v in stored["ok_reads"]) if p])
            row = conn.execute(_WAITING, {"second_ok_read": second, "oldest": at - CALL_MAX_AGE}).fetchone()
        assert row is not None
        if fixed_ok and not fixed_bytes and not self._bytes_note_logged:
            self._bytes_note_logged = True
            log.info(
                "calls refresh: the last facts runs record no billed bytes; the reserve per run stays "
                "HUB_CALLS_REFRESH_RUN_RESERVE_BYTES"
            )
        return View(
            now=at,
            stored=stored,
            calls_watermark=watermark,
            fixed_ok=fixed_ok,
            last_fixed_attempt=attempt,
            fixed_run_bytes=fixed_bytes,
            second_ok_read=second,
            waiting_call=int(row[0] or 0),
            waiting_lead=int(row[1] or 0),
            resolvable=int(row[2] or 0),
        )

    def _log_overdue(self, view: View) -> None:
        """One info line per fixed time that passed `SLOT_WAIT_MAX` ago with no facts run covering it."""
        slot = overdue_slot(view.now, self.facts_times, self.work_stop, view.last_fixed_attempt)
        if slot is None or self._overdue_logged == (ist_day(view.now), slot):
            return
        self._overdue_logged = (ist_day(view.now), slot)
        log.info(
            "calls refresh: the fixed facts run of %s IST has not started; no longer waiting for it",
            slot.strftime("%H:%M"),
        )

    def _log_change(self, decided: Plan) -> None:
        before, after = self._last_outcome, decided.outcome
        self._last_outcome = after
        if before == after:
            return
        if after == "allowance_low":
            log.info(
                "calls refresh: waiting, the facts allowance left above today's reserve of %.3f GB is "
                "below the %.3f GB a read is expected to take",
                decided.reserve / 1e9,
                decided.expected_bytes / 1e9,
            )
        elif after == "day_reads_cap":
            log.info(
                "calls refresh: today's %d reads are done (HUB_CALLS_REFRESH_DAY_MAX_READS); no more today",
                self.settings.day_max_reads,
            )
        elif before in _NOTABLE:
            log.info("calls refresh: no longer skipping for %s", before)

    def _waiting(self, view: View) -> dict[str, int]:
        return {"call": view.waiting_call, "resolvable": view.resolvable, "lead": view.waiting_lead}

    def _skip(self, view: View, detail: dict[str, Any], reason: str, *, force: bool = False) -> None:
        self._count_skip(reason, view.now)
        if not force and self._last_flush is not None and view.now - self._last_flush < SKIP_FLUSH:
            return
        out = copy.deepcopy(detail)
        out["status"] = "skipped"
        out["skip_reason"] = reason
        out["waiting"] = self._waiting(view)
        self._write_state(out, None, view.now)

    def _write_state(
        self, detail: dict[str, Any], watermark: datetime | None, now: datetime, *, remember: bool = True
    ) -> bool:
        """Write the state row (pending skips added) in its own short transaction on a fresh
        connection; with `remember`, keep `detail` as the remembered detail first, whatever the
        write's outcome. Never raises: a failure is logged once, and False returned."""
        if remember:
            self._memory = copy.deepcopy(detail)
        out = copy.deepcopy(detail)
        self._merge_skips(out)
        try:
            with self._connect() as conn, transaction(conn, DEFAULT_TIMEOUTS):
                bookkeeping.put_state(conn, LANE, SOURCE, watermark=watermark, detail=out)
        except Exception as exc:
            if not self._state_warned:
                self._state_warned = True
                log.warning("calls refresh: its state row could not be written (%s)", _code(exc))
            return False
        self._state_warned = False
        self._pending.clear()
        self._last_flush = now
        return True

    def _read(self, source: Any, view: View, decided: Plan, beater: Beater) -> RefreshReport:
        before = decided.detail
        detail = copy.deepcopy(before)
        start = view.now
        detail["today"]["reads"] += 1
        detail.update(last_attempt_at=_iso(start), status="reading", skip_reason=None)
        detail["waiting"] = self._waiting(view)
        report = RefreshReport("ok", resolvable=view.resolvable)
        started = clock.monotonic()
        stats: Mapping[str, Any] | None = None
        watermark: datetime | None = None
        recheck_ok = False
        window: tuple[datetime, datetime | None] | None = None
        assert view.calls_watermark is not None  # plan() reads only with a watermark
        try:
            with self._connect() as conn:
                with transaction(conn, DEFAULT_TIMEOUTS):
                    keys = conn.execute(
                        _RESOLVABLE_KEYS,
                        {"second_ok_read": view.second_ok_read, "oldest": start - CALL_MAX_AGE},
                    ).fetchall()
                    prime, known = getattr(source, "prime_india", None), getattr(source, "known_india", None)
                    india = None
                    if callable(prime) and callable(known) and known() is None:
                        india = [r[0] for r in conn.execute(_INDIA_IDS).fetchall()]
                if india is not None:
                    prime(india)  # type: ignore[misc]
                since = view.calls_watermark - self.facts_settings.overlap
                with_dials = dials_on(source)
                window = source.calls_window(since) if with_dials and self.settings.dials else None
                # the attempt goes on record before a byte is spent; without that, no read
                if not self._write_state(detail, None, start, remember=False):
                    self._count_skip("state_unavailable", start)
                    log.warning("calls refresh: skipped, the attempt could not be put on record")
                    return RefreshReport("state_unavailable", resolvable=view.resolvable)
                self._memory = copy.deepcopy(detail)
                with beater.stage("calls refresh read"):
                    try:
                        rows = facts_sync.trim_calls(
                            source.calls_between(
                                since, None, name=QUERY_NAME, keep=decided.reserve, timeout_s=READ_TIMEOUT_S
                            )
                        )
                    finally:
                        # this read's statistics leave the runner now: a fixed run counts its own only
                        stats = facts_sync.source_query_stats(source)
                kept, dials = facts_sync.split_kept(rows, with_dials)
                report.calls_read, report.dials_read = len(kept), len(dials)
                read_ids = known() if callable(known) else None
                written = facts_sync.FactsReport(run_id=0)
                beater()
                with beater.stage("calls refresh write"), transaction(conn, self.write_timeouts):
                    touched = facts_sync.write_calls_only(
                        conn, kept, dials if window is not None else [], window, self.facts_settings, start,
                        written, read_ids=read_ids or (),
                    )  # fmt: skip
                counts = written.counts
                report.calls_inserted = int(counts.get("calls_inserted", 0))
                report.calls_updated = int(counts.get("calls_updated", 0))
                report.calls_unknown_lead = int(counts.get("calls_unknown_lead", 0))
                report.dials_written = int(counts.get("dials_leads_written", 0))
                report.dials_overlapping = int(counts.get("dials_overlapping", 0))
                starts = [c.started_at for c in kept if c.started_at is not None]
                watermark = max(starts) if starts else None
                beater()
                try:
                    again = poller.recheck_leads(conn, self.poller_settings, touched, beat=beater)
                    report.jobs_created = again.jobs_created
                    if keys:
                        with transaction(conn, DEFAULT_TIMEOUTS):
                            got = conn.execute(
                                _RESOLVED, [[k[0] for k in keys], [k[1] for k in keys]]
                            ).fetchone()
                        report.resolved = int(got[0] or 0) if got else 0
                    recheck_ok = True
                except Exception as exc:
                    log.warning(
                        "calls refresh: the calls are stored, but the waiting transcripts could not be "
                        "re-decided now (%s); the next poll does it",
                        _code(exc),
                    )
        except DayAccountUnavailable:
            # no read ran: not an attempt; the detail before it is put back, tried again next tick
            self._memory = copy.deepcopy(before)
            self._skip(view, before, "day_account_unavailable", force=True)
            return RefreshReport("day_account_unavailable", resolvable=view.resolvable)
        except TotalBytesCapExceeded as exc:
            report.outcome = "refused"
            report.error = bookkeeping.describe_exception(exc)
            report.bytes = _bytes_of(stats)
            report.seconds = clock.monotonic() - started
            until = exc.resets_at if exc.resets_at is not None else next_midnight(start)
            detail.update(status="refused", skip_reason=None, error=report.error, stopped_until=_iso(until))
            detail["today"]["refused"] += 1
            self._finish(detail, report, None, start)
            if self._refusal_logged != ist_day(start):
                self._refusal_logged = ist_day(start)
                log.warning(
                    "calls refresh: refused for today (%s); no more calls refreshes until %s, the fixed "
                    "facts runs go on",
                    _code(exc),
                    until.astimezone(IST).strftime("%Y-%m-%d %H:%M IST"),
                )
            return report
        except Exception as exc:
            failures = _count(detail.get("failures_in_row")) + 1
            retry_at = start + backoff_after(failures)
            report.outcome = "failed"
            report.error = bookkeeping.describe_exception(exc)
            report.bytes = _bytes_of(stats)
            report.seconds = clock.monotonic() - started
            detail.update(
                status="failed", skip_reason=None, error=report.error, failures_in_row=failures,
                next_allowed_at=_iso(retry_at),
            )  # fmt: skip
            detail["today"]["failed"] += 1
            self._finish(detail, report, None, start)
            log.warning(
                "calls refresh failed (attempt %d in a row): %s; next try after %s IST",
                failures,
                _code(exc),
                retry_at.astimezone(IST).strftime("%H:%M"),
            )
            return report
        report.bytes = _bytes_of(stats)
        report.seconds = clock.monotonic() - started
        if recheck_ok:
            detail["gap_now_min"] = next_gap(self.settings, report.resolved)
        detail.update(
            status="ok", skip_reason=None, error=None, failures_in_row=0, next_allowed_at=None,
            last_ok_at=_iso(start),
            ok_reads=[_iso(p) for p in _ok_reads([_iso(start), *detail["ok_reads"]])],
        )  # fmt: skip
        detail["today"]["ok"] += 1
        detail["today"]["calls_inserted"] += report.calls_inserted
        detail["today"]["jobs_created"] += report.jobs_created
        self._finish(detail, report, watermark, start)
        log.info(
            "calls refresh: %d calls read (%d new, %d updated, %d dials written, %d of leads not stored), "
            "resolvable before %d, resolved %d, jobs created %d, %.3f GB, %.1f s; next in %d min",
            report.calls_read, report.calls_inserted, report.calls_updated, report.dials_written,
            report.calls_unknown_lead, report.resolvable, report.resolved, report.jobs_created,
            report.bytes / 1e9, report.seconds, detail["gap_now_min"],
        )  # fmt: skip
        if window is not None:
            log.info("calls refresh: %d stored dial rows overlapped the window", report.dials_overlapping)
        return report

    def _finish(self, detail: dict[str, Any], report: RefreshReport, watermark: datetime | None,
                now: datetime) -> None:  # fmt: skip
        detail["last"] = report.last()
        detail["today"]["bytes"] += report.bytes
        self._write_state(detail, watermark, now)
