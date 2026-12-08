"""Facts backfill (design 4.4 steps 1 to 4): people, leads, calls and activity for a window of
months, through the same facts sync, in bounded batches, resumable.

How it runs:
- The full reads (people, leads with every India lead id) are taken once, at the start of the
  process, and reused by every batch, so the leads view is scanned once.
- Calls are loaded in batches of `batch_days` by call time, oldest first; activity in the same
  batches by landing time, only for the last `activity_days`. Each batch is one ordinary facts run
  (`run_facts_sync`): one transaction, its own `sync_run` row, upserts that write only changed
  rows, watermarks that only move forward.
- Progress is kept in `sync_state` (lane facts, source `facts_backfill`): the window and the end of
  the last batch that committed. A rerun resumes after it; a finished backfill is not repeated
  unless `restart` is asked for. A batch that fails leaves the earlier batches in place.
- With HUB_FACTS_DIALS=on each batch also replaces the stored dials of its own slice of time
  (`lead_dial`, sync.facts); `--load-dials` is the cheaper first load of the dials.
- Only counts are printed: no ids, names or text.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import psycopg

from hub_worker.db import bookkeeping
from hub_worker.db.connection import Timeouts, transaction
from hub_worker.sources.facts import ActivityRow, CallRow, LeadRow, PersonRow, dials_on
from hub_worker.status_map import StatusMap
from hub_worker.sync.facts import FactsReport, run_facts_sync
from hub_worker.sync.settings import FactsSettings

PROGRESS = "facts_backfill"
LANE = "facts"


class WindowSource(Protocol):
    """What the backfill needs from the real source: the full reads, calls and activity between
    two instants, the direct lookups, and its query statistics."""

    def people(self) -> list[PersonRow]: ...
    def leads(self) -> list[LeadRow]: ...
    def india_lead_ids(self) -> set[str]: ...
    def calls_between(self, since: datetime, until: datetime | None) -> list[CallRow]: ...
    def activity_between(self, since: datetime, until: datetime | None) -> list[ActivityRow]: ...
    def lookup_leads(self, lead_ids: Iterable[str]) -> list[LeadRow]: ...
    def lookup_calls(self, lead_ids: Iterable[str]) -> list[CallRow]: ...
    def query_stats(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Snapshot:
    people: list[PersonRow]
    leads: list[LeadRow]
    india_ids: set[str]


class BatchSource:
    """A `FactsSource` for one batch: the snapshot's full reads and the batch's calls and
    activity, whatever watermark the sync asks from."""

    def __init__(
        self,
        base: WindowSource,
        snap: Snapshot,
        start: datetime,
        end: datetime,
        activity_from: datetime | None,
    ) -> None:
        self._base, self._snap = base, snap
        self.start, self.end, self.activity_from = start, end, activity_from

    def people(self) -> list[PersonRow]:
        return list(self._snap.people)

    def leads(self) -> list[LeadRow]:
        return list(self._snap.leads)

    def india_lead_ids(self) -> set[str]:
        return set(self._snap.india_ids)

    @property
    def dials(self) -> bool:
        """The base source's HUB_FACTS_DIALS: every dial of the batch with `kept` set."""
        return dials_on(self._base)

    def calls(self, since: datetime | None) -> list[CallRow]:
        return self._base.calls_between(self.start, self.end)

    def calls_window(self, since: datetime | None) -> tuple[datetime, datetime | None]:
        """A batch reads [start, end): the facts run replaces the stored dials of that slice only."""
        return (self.start, self.end)

    def activity(self, since: datetime | None) -> list[ActivityRow]:
        if self.activity_from is None or self.end <= self.activity_from:
            return []
        return self._base.activity_between(max(self.start, self.activity_from), self.end)

    def lookup_leads(self, lead_ids: Iterable[str]) -> list[LeadRow]:
        return self._base.lookup_leads(lead_ids)

    def lookup_calls(self, lead_ids: Iterable[str]) -> list[CallRow]:
        return self._base.lookup_calls(lead_ids)

    def query_stats(self) -> dict[str, Any]:
        return self._base.query_stats()


def plan_batches(start: datetime, end: datetime, batch_days: int) -> list[tuple[datetime, datetime]]:
    if batch_days < 1:
        raise ValueError("batch_days must be at least 1")
    out, cur = [], start
    while cur < end:
        nxt = min(cur + timedelta(days=batch_days), end)
        out.append((cur, nxt))
        cur = nxt
    return out


@dataclass(frozen=True)
class Plan:
    window_start: datetime
    window_end: datetime
    batch_days: int
    activity_from: datetime | None
    done_until: datetime | None = None
    finished: bool = False

    def batches(self) -> list[tuple[datetime, datetime]]:
        return plan_batches(self.window_start, self.window_end, self.batch_days)

    def remaining(self) -> list[tuple[datetime, datetime]]:
        return [b for b in self.batches() if self.done_until is None or b[1] > self.done_until]

    def detail(self) -> dict[str, Any]:
        return {
            "window_start": self.window_start.isoformat(),
            "window_end": self.window_end.isoformat(),
            "batch_days": self.batch_days,
            "activity_from": self.activity_from.isoformat() if self.activity_from else None,
            "done_until": self.done_until.isoformat() if self.done_until else None,
            "batches_total": len(self.batches()),
            "finished": self.finished,
        }

    @classmethod
    def from_detail(cls, d: dict[str, Any]) -> Plan | None:
        try:
            return cls(
                window_start=datetime.fromisoformat(d["window_start"]),
                window_end=datetime.fromisoformat(d["window_end"]),
                batch_days=int(d["batch_days"]),
                activity_from=datetime.fromisoformat(d["activity_from"]) if d.get("activity_from") else None,
                done_until=datetime.fromisoformat(d["done_until"]) if d.get("done_until") else None,
                finished=bool(d.get("finished")),
            )
        except (KeyError, TypeError, ValueError):
            return None


def _read_plan(conn: psycopg.Connection) -> Plan | None:
    with transaction(conn):
        state = bookkeeping.get_state(conn, LANE, PROGRESS)
    return Plan.from_detail(state.detail) if state.detail else None


def _write_plan(conn: psycopg.Connection, plan: Plan) -> None:
    with transaction(conn):
        bookkeeping.put_state(conn, LANE, PROGRESS, watermark=None, detail=plan.detail())


@dataclass
class BackfillResult:
    ok: bool
    batches_run: int = 0
    batches_total: int = 0
    finished: bool = False
    error: str | None = None


def _day(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%d")


def run_backfill(
    connect: Callable[[], psycopg.Connection],
    source: WindowSource,
    status_map: StatusMap,
    settings: FactsSettings,
    *,
    window_start: datetime,
    window_end: datetime,
    batch_days: int,
    activity_from: datetime | None,
    restart: bool = False,
    timeouts: Timeouts | None = None,
    out: Callable[[str], None] = print,
) -> BackfillResult:
    """Run (or resume) the backfill. The window arguments are used for a new backfill; an
    unfinished one keeps the window it started with."""
    with connect() as conn:
        stored = _read_plan(conn)
    if stored is not None and not restart:
        if stored.finished:
            window = f"{_day(stored.window_start)} to {_day(stored.window_end)}"
            out(f"facts backfill: already complete for {window}; use --restart to run it again")
            return BackfillResult(ok=True, batches_total=len(stored.batches()), finished=True)
        plan = stored
        out(f"facts backfill: resuming {_day(plan.window_start)} to {_day(plan.window_end)}, "
            f"{len(plan.remaining())} of {len(plan.batches())} batches left")  # fmt: skip
    else:
        plan = Plan(window_start, window_end, batch_days, activity_from)
        with connect() as conn:
            _write_plan(conn, plan)
        out(f"facts backfill: {_day(plan.window_start)} to {_day(plan.window_end)} in "
            f"{len(plan.batches())} batches of up to {plan.batch_days} days")  # fmt: skip

    batches = plan.batches()
    remaining = plan.remaining()
    result = BackfillResult(ok=False, batches_total=len(batches))
    try:
        snap = Snapshot(source.people(), source.leads(), source.india_lead_ids())
    except Exception as exc:
        result.error = bookkeeping.describe_exception(exc)
        out(f"facts backfill: reading people and leads failed: {result.error}; nothing was written")
        return result
    out(f"facts backfill: read {len(snap.people)} people, {len(snap.leads)} lead cycle rows, "
        f"{len(snap.india_ids)} India lead ids")  # fmt: skip
    for start, end in remaining:
        number = batches.index((start, end)) + 1
        batch = BatchSource(source, snap, start, end, plan.activity_from)
        try:
            with connect() as conn:
                report = run_facts_sync(conn, batch, status_map, settings, timeouts=timeouts)
        except Exception as exc:
            result.error = bookkeeping.describe_exception(exc)
            out(f"facts backfill: batch {number}/{len(batches)} ({_day(start)} to {_day(end)}) failed: "
                f"{result.error}; earlier batches are kept, rerun to resume")  # fmt: skip
            return result
        plan = Plan(plan.window_start, plan.window_end, plan.batch_days, plan.activity_from, done_until=end,
                    finished=end >= plan.window_end)  # fmt: skip
        with connect() as conn:
            _write_plan(conn, plan)
        result.batches_run += 1
        out(_batch_line(number, len(batches), start, end, report))
    result.ok = True
    result.finished = True
    out(f"facts backfill: complete, {result.batches_run} batches run in this process")
    return result


def _batch_line(number: int, total: int, start: datetime, end: datetime, report: FactsReport) -> str:
    c = report.counts
    written = lambda p: c.get(f"{p}_inserted", 0) + c.get(f"{p}_updated", 0)  # noqa: E731
    billed = (report.bq or {}).get("bytes_billed", 0)
    return (
        f"facts backfill: batch {number}/{total} {_day(start)} to {_day(end)}: "
        f"people written {written('people')}, leads written {written('leads')}, "
        f"calls read {c.get('calls_read', 0)} written {written('calls')} "
        f"(unknown lead {c.get('calls_unknown_lead', 0)}), "
        f"activity read {c.get('activity_read', 0)} written {written('activity')}, "
        f"bytes billed {billed:,}"
    )
