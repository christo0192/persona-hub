"""Load this lead: the worker side of a person's ask to see again a lead the nightly step removed.

The browser queues a request through api.lead_load_ask and polls api.lead_load_poll; this loop
answers the queue. Off unless HUB_LEAD_LOAD=on: off, it publishes {"on": false} once and reads
nothing. Each tick (every HUB_LEAD_LOAD_EVERY_S in working hours), while the service holds the facts
lock (never beside a fixed facts run or a calls refresh; when a run holds it the tick only publishes
the status row):

1. Lost leases go back to the queue and requests queued for 14 hours expire
   (worker.lead_load_reclaim); the status row is published (sync_state facts / lead_load: on, the
   heartbeat, the working hours, the caps, and `limit` while the day's `lookup` allowance cannot
   hold one more pair of reads).
2. Nothing is claimed while `limit` holds, the day's loads (HUB_LEAD_LOAD_DAY_MAX) are done or the
   BigQuery day account cannot be read: the requests stay queued and read `limit` or wait.
3. Up to HUB_LEAD_LOAD_BATCH leads are claimed with every request whose id the database does not
   hold (worker.lead_load_claim). Only a lead the dashboard once held and does not store now (it
   has a removal record) and that is not erased needs a read; every other request is answered
   without one.
4. One `lookup_leads` for the leads that need a read, on the day account's `lookup` allowance (a
   hit is also the India check). For each lead found, the owner and manager the facts writer would
   store (`sync.facts.lead_owner`), then worker.lead_load_scope: how many of its askers may open it.
   One `lookup_calls` for the leads with at least one asker in scope; none when there is none.
5. Only once the reads succeeded, every answer that needs no store is given, in one transaction:
   not held, erased, stored (the stored row decides who may open it), not in the source, no asker
   in scope, and the askers out of scope of a lead about to be loaded for others
   (worker.lead_load_decline). A read error fails every request of the claim alike
   (worker.lead_load_fail with p_batch): retried once, then failed, whatever its id.
6. Each lead with an asker in scope is stored in its own transaction (`sync.facts.store_one_lead`:
   the teams lock first, as a fixed run takes it, then that lead's row, India id, calls and dials
   only, never any other lead's row) together with worker.lead_load_mark_loaded, so the keep reason
   `loaded` is committed with the lead; the transaction's last statement checks the erasure list
   again. When no request is marked (a reclaim took them back) or the lead is under erasure now,
   the whole store rolls back. A lead removed with its analysis gets it back at once
   (`archive.restore.restore_one`, on its own archive reader with a bounded wait: never a model run,
   never a transcript read); a read error leaves the restore pending for the pass after the next
   facts run. Its old transcripts are not decided again here, so a load leaves no job for the model.
   A write error fails that lead only (retried once).

The lease: worker.lead_load_extend renews it before the calls lookup and before each lead's store
and restore; a lead whose requests a reclaim took back (it returns 0) is left for a later tick.
Every negative is released no earlier than the first claim plus HUB_LEAD_LOAD_RELEASE_S (the
database holds it back), so no answer tells by its timing whether an id exists. Each BigQuery query
(dry run and run) waits at most `READ_TIMEOUT_S`, so a hung query cannot hold the facts lock, and the
two lookups, the stores and the restores of one tick fit well inside one lease. Logs carry counts
and codes only, never a lead id or anything a person typed.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from datetime import time as dtime
from typing import Any

import psycopg

from hub_worker.archive.restore import restore_one
from hub_worker.db import bookkeeping
from hub_worker.db.connection import DEFAULT_TIMEOUTS, Timeouts, transaction
from hub_worker.logs import get_logger
from hub_worker.sources.bq_day import LOOKUP
from hub_worker.sources.facts import LeadRow, dials_on
from hub_worker.status_map import StatusMap
from hub_worker.sync import facts as facts_sync
from hub_worker.sync.beat import Beater, as_beater
from hub_worker.sync.settings import FactsSettings, LeadLoadSettings
from hub_worker.workdays import IST

log = get_logger(__name__)

LANE = "facts"
SOURCE = "lead_load"
# the room a batch needs before its first read: the leads lookup and the calls lookup together, so a
# batch never spends the first and is refused the second
READ_PAIR_BYTES = 3_000_000_000
# the most one lookup or archive query may take (its dry run and its run, each)
READ_TIMEOUT_S = 120.0
LEASE_S = 900
EXPIRE_HOURS = 14
QUEUE_MAX = 50


@dataclass
class TickReport:
    """One tick, counts only."""

    outcome: str  # off, lock_busy, limit, idle, ran, failed
    claimed: int = 0
    loaded: int = 0
    answered: int = 0  # requests answered with no load: not held, erased, stored, not in the source...
    stored: int = 0
    failed: int = 0
    lost: int = 0  # leads left because a reclaim took their requests back
    reads: int = 0
    reasons: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Group:
    """The claimed requests of one lead id (None: those whose id the database does not hold)."""

    lead_id: str | None
    requests: int
    erased: bool
    stored: bool
    retired: bool

    @property
    def needs_read(self) -> bool:
        return self.lead_id is not None and self.retired and not self.stored and not self.erased


def _code(exc: BaseException) -> str:
    return type(exc).__name__


class LeaseLost(RuntimeError):
    """A reclaim took this worker's requests of a lead back: the store rolls back."""


class ErasedMeanwhile(RuntimeError):
    """The lead was put under erasure while it was being stored: the store rolls back."""


class LeadLoader:
    """The lead loads of one worker process (see the module text). Not thread-safe: the service runs
    one tick at a time, under the facts lock."""

    def __init__(
        self,
        connect: Callable[[], psycopg.Connection],
        source: Any,
        settings: LeadLoadSettings,
        facts_settings: FactsSettings,
        status_map: StatusMap,
        *,
        worker_id: str,
        work_start: dtime,
        work_stop: dtime,
        account: Any | None = None,
        archive_reader: Any | None = None,
        write_timeouts: Timeouts | None = None,
    ) -> None:
        self._connect = connect
        self.source = source
        self.settings = settings
        self.facts_settings = facts_settings
        self.status_map = status_map
        self.worker_id = worker_id
        self.work_start = work_start
        self.work_stop = work_stop
        self.account = account
        self.archive_reader = archive_reader
        self.write_timeouts = write_timeouts or Timeouts(
            statement_ms=300_000, lock_ms=30_000, idle_in_transaction_ms=600_000
        )
        self._off_published = False

    # ------------------------------------------------------------ the status row
    def _room_short(self) -> bool:
        """True while the day's lookup allowance cannot hold one more pair of reads."""
        if self.account is None:
            return False
        return self.account.room(LOOKUP) < READ_PAIR_BYTES

    def detail(self, now: datetime, *, limit: bool) -> dict[str, Any]:
        s = self.settings
        out: dict[str, Any] = {
            "on": True,
            "beat_at": now.isoformat(),
            "work_start": self.work_start.strftime("%H:%M"),
            "work_stop": self.work_stop.strftime("%H:%M"),
            "day_max": s.day_max,
            "user_day_max": s.user_day_max,
            "queue_max": QUEUE_MAX,
            "limit": limit,
            "limit_day": now.astimezone(IST).date().isoformat(),
        }
        if self.account is not None:
            out["lookup_used"] = int(self.account.used(LOOKUP))
            out["lookup_limit"] = int(self.account.limit(LOOKUP))
        return out

    def publish(self, conn: psycopg.Connection) -> bool:
        """Publish the status row (the tick's, or alone while a fixed run holds the lock). Returns
        whether the lookup allowance is short."""
        short = self._room_short()
        with transaction(conn, DEFAULT_TIMEOUTS):
            now = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
            bookkeeping.put_state(conn, LANE, SOURCE, watermark=None, detail=self.detail(now, limit=short))
        return short

    def publish_off(self) -> None:
        """HUB_LEAD_LOAD off: once, the status row says so (the app then hides the offer)."""
        if self._off_published:
            return
        with self._connect() as conn, transaction(conn, DEFAULT_TIMEOUTS):
            bookkeeping.put_state(conn, LANE, SOURCE, watermark=None, detail={"on": False})
        self._off_published = True

    def publish_only(self) -> None:
        """A fixed facts run or a calls refresh holds the lock: the status row only. Never raises."""
        try:
            with self._connect() as conn:
                self.publish(conn)
        except Exception as exc:
            log.warning("lead load: the status row could not be written (%s)", _code(exc))

    # ------------------------------------------------------------ the tick
    def tick(self, beat: Callable[[], None] | Beater | None = None) -> TickReport:
        """One tick (the module text). A database error propagates (the loop logs it)."""
        beater = as_beater(beat)
        with self._connect() as conn:
            with transaction(conn, DEFAULT_TIMEOUTS):
                got = conn.execute("select worker.lead_load_reclaim(%s)", [EXPIRE_HOURS]).fetchone()
                reclaimed = got[0] if got else None
                counts = conn.execute("select worker.lead_load_counts()").fetchone()[0]  # type: ignore[index]
            if reclaimed and any(reclaimed.get(k) for k in ("requeued", "failed", "expired")):
                log.info(
                    "lead load reclaim: %d queued again, %d failed, %d expired",
                    int(reclaimed["requeued"]), int(reclaimed["failed"]), int(reclaimed["expired"]),
                )  # fmt: skip
            short = self.publish(conn)
            if short or int(counts.get("loaded", 0)) >= self.settings.day_max:
                return TickReport("limit")
            if self.account is not None and self.account.snapshot().stopped:
                return TickReport("idle")  # the day account cannot be read or saved: nothing is claimed
            if not int(counts.get("queued", 0)):
                return TickReport("idle")
            with transaction(conn, DEFAULT_TIMEOUTS):
                rows = conn.execute(
                    "select lead_id, requests, erased, stored, retired"
                    " from worker.lead_load_claim(%s, %s, %s, %s)",
                    [self.worker_id, LEASE_S, self.settings.batch, self.settings.release_s],
                ).fetchall()
            groups = [Group(r[0], int(r[1]), bool(r[2]), bool(r[3]), bool(r[4])) for r in rows]
            if not groups:
                return TickReport("idle")
            report = TickReport("ran", claimed=sum(g.requests for g in groups))
            self._work(conn, groups, report, beater)
        self._log(report)
        return report

    def _work(
        self, conn: psycopg.Connection, groups: list[Group], report: TickReport, beater: Beater
    ) -> None:
        wanted = sorted(g.lead_id for g in groups if g.needs_read and g.lead_id is not None)
        answers: dict[str | None, str] = {}  # lead -> the reason of its negatives, given after the reads
        found: dict[str, LeadRow] = {}
        in_scope: set[str] = set()
        calls: dict[str, list] = defaultdict(list)
        dials: dict[str, list] = defaultdict(list)
        with_dials = dials_on(self.source)
        for g in groups:
            if g.lead_id is None:
                answers[None] = "not_held"
            elif g.erased:
                answers[g.lead_id] = "erased"
            elif g.stored:
                with transaction(conn, DEFAULT_TIMEOUTS):
                    self._scope(conn, g.lead_id, None, None)
                answers[g.lead_id] = "out_of_scope"
            elif not g.retired:
                answers[g.lead_id] = "not_held"  # its removal record went since the ask
        if wanted:
            try:
                with beater.stage("lead load lookup"):
                    report.reads += 1
                    looked = self.source.lookup_leads(wanted)
                asked = set(wanted)
                rows, _ = facts_sync.dedupe_leads(
                    r
                    for r in (replace(x, lead_id=(x.lead_id or "").strip()) for x in looked)
                    if r.lead_id in asked
                )
                found = {r.lead_id: r for r in rows}
                for lead_id in wanted:
                    row = found.get(lead_id)
                    if row is None:
                        answers[lead_id] = "not_in_source"
                        continue
                    try:
                        with transaction(conn, DEFAULT_TIMEOUTS):
                            owner, manager = facts_sync.lead_owner(conn, row, self.status_map)
                    except ValueError:
                        answers[lead_id] = "lead_error"  # a row the facts writer would refuse
                        continue
                    with transaction(conn, DEFAULT_TIMEOUTS):
                        n = self._scope(conn, lead_id, owner, manager)
                    if n:
                        in_scope.add(lead_id)
                    else:
                        answers[lead_id] = "out_of_scope"
                if in_scope:
                    with transaction(conn, DEFAULT_TIMEOUTS):
                        held = self._extend(conn, None)
                    if not held:
                        log.warning("lead load: a reclaim took the claim back; left for a later tick")
                        return
                    with beater.stage("lead load lookup"):
                        report.reads += 1
                        history = facts_sync.trim_calls(self.source.lookup_calls(sorted(in_scope)))
                    kept, unkept = facts_sync.split_kept(history, with_dials)
                    for c in kept:
                        calls[c.lead_id].append(c)
                    for d in unkept:
                        dials[d.lead_id].append(d)
            except Exception as exc:
                if isinstance(exc, psycopg.OperationalError):
                    raise
                log.warning("lead load: a lookup for %d leads failed (%s); every request of the batch is "
                            "retried once, then fails", len(wanted), _code(exc))  # fmt: skip
                with transaction(conn, DEFAULT_TIMEOUTS):
                    for g in groups:
                        report.failed += self._fail(conn, g.lead_id, "read_error", retry=True, batch=True)
                return
        # the reads are done: every answer that needs no store, the askers out of scope of a lead
        # loaded for others included, before any store
        with transaction(conn, DEFAULT_TIMEOUTS):
            for lead_id, reason in answers.items():
                report.answered += self._finish(conn, lead_id, reason, None)
                report.reasons[reason] = report.reasons.get(reason, 0) + 1
            for lead_id in sorted(in_scope):
                declined = self._decline(conn, lead_id, "out_of_scope")
                if declined:
                    report.answered += declined
                    report.reasons["out_of_scope"] = report.reasons.get("out_of_scope", 0) + 1
        for lead_id in sorted(in_scope):
            self._store(
                conn, found[lead_id], calls[lead_id], dials[lead_id] if with_dials else None, report, beater
            )

    def _store(
        self, conn: psycopg.Connection, row: LeadRow, calls: list, dials: list | None, report: TickReport,
        beater: Beater,
    ) -> None:  # fmt: skip
        lead_id = row.lead_id
        written = facts_sync.FactsReport(run_id=0)
        with transaction(conn, DEFAULT_TIMEOUTS):
            held = self._extend(conn, lead_id)
        if not held:
            report.lost += 1  # a reclaim took its requests back: a later tick takes the lead again
            return
        try:
            with beater.stage("lead load write"), transaction(conn, self.write_timeouts):
                # the whole claim's lease, so a lead late in a large batch keeps its requests; it also
                # locks the request rows before the lead's, the order an erasure takes them in
                self._extend(conn, None)
                now = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
                stored = facts_sync.store_one_lead(
                    conn, row, calls, dials, self.status_map, self.facts_settings, now, written
                )
                if stored:
                    got = conn.execute(
                        "select worker.lead_load_mark_loaded(%s, %s)", [self.worker_id, lead_id]
                    ).fetchone()
                    if not got or not got[0]:
                        raise LeaseLost
                    # the last statement: an erasure committed while the lead was written undoes it
                    if conn.execute(facts_sync.LEAD_ERASED, [lead_id]).fetchone():
                        raise ErasedMeanwhile
        except LeaseLost:
            report.lost += 1
            log.warning("lead load: a reclaim took a lead's requests back while it was written; rolled back")
            return
        except ErasedMeanwhile:
            with transaction(conn, DEFAULT_TIMEOUTS):
                self._finish(conn, lead_id, "erased", None)
            return
        except Exception as exc:
            if isinstance(exc, psycopg.OperationalError):
                raise
            log.warning("lead load: a lead could not be stored (%s); retried once, then it fails", _code(exc))
            with transaction(conn, DEFAULT_TIMEOUTS):
                report.failed += self._fail(conn, lead_id, "write_error", retry=True, batch=False)
            return
        analysis = None
        if stored:
            with transaction(conn, DEFAULT_TIMEOUTS):
                held = self._extend(conn, lead_id)
            # without its requests (reclaimed after the commit, the keep reason is stored) the restore
            # is left to the pass after the next facts run
            analysis = self._restore(conn, lead_id, beater) if held else None
        with transaction(conn, DEFAULT_TIMEOUTS):
            self._finish(conn, lead_id, "out_of_scope", analysis)
        if stored:
            report.loaded += 1
        else:
            report.stored += 1  # stored meanwhile (or erased): its askers are answered from the stored row

    def _restore(self, conn: psycopg.Connection, lead_id: str, beater: Beater) -> str:
        """The analysis a loaded lead gets back: none (never analysed), restored, partial, or restoring
        (the restore stays pending for the pass after the next facts run). Beats while it reads the
        archive. Raises only a lost connection."""
        with beater.stage("lead load restore"):
            return self._restore_now(conn, lead_id)

    def _restore_now(self, conn: psycopg.Connection, lead_id: str) -> str:
        try:
            with transaction(conn, DEFAULT_TIMEOUTS):
                got = conn.execute(
                    "select restore_state from worker.restore_record(%s)", [lead_id]
                ).fetchone()
            if got is None:
                return "none"
            if got[0] == "partial":
                return "partial"
            if got[0] != "pending" or self.archive_reader is None:
                return "restoring"
            result = restore_one(conn, self.archive_reader, lead_id)
        except Exception as exc:
            if isinstance(exc, psycopg.OperationalError):
                raise
            log.warning("lead load: the restore of a loaded lead failed (%s); it stays pending", _code(exc))
            return "restoring"
        if result.get("result") == "restored":
            return "restored" if result.get("exact") else "partial"
        return "restoring"

    # ------------------------------------------------------------ the database calls
    def _extend(self, conn: psycopg.Connection, lead_id: str | None) -> int:
        got = conn.execute(
            "select worker.lead_load_extend(%s, %s, %s)", [self.worker_id, lead_id, LEASE_S]
        ).fetchone()
        return int(got[0] or 0) if got else 0

    def _decline(self, conn: psycopg.Connection, lead_id: str, reason: str) -> int:
        got = conn.execute(
            "select worker.lead_load_decline(%s, %s, %s)", [self.worker_id, lead_id, reason]
        ).fetchone()
        return int(got[0] or 0) if got else 0

    def _scope(self, conn: psycopg.Connection, lead_id: str, owner: int | None, manager: int | None) -> int:
        got = conn.execute(
            "select worker.lead_load_scope(%s, %s, %s, %s)", [self.worker_id, lead_id, owner, manager]
        ).fetchone()
        return int(got[0] or 0) if got else 0

    def _finish(
        self, conn: psycopg.Connection, lead_id: str | None, reason: str, analysis: str | None
    ) -> int:
        got = conn.execute(
            "select worker.lead_load_finish(%s, %s, %s, %s)", [self.worker_id, lead_id, reason, analysis]
        ).fetchone()
        return int(got[0] or 0) if got else 0

    def _fail(
        self, conn: psycopg.Connection, lead_id: str | None, reason: str, *, retry: bool, batch: bool
    ) -> int:
        got = conn.execute(
            "select worker.lead_load_fail(%s, %s, %s, %s, %s)",
            [self.worker_id, lead_id, reason, retry, batch],
        ).fetchone()
        return int(got[0] or 0) if got else 0

    def _log(self, report: TickReport) -> None:
        log.info(
            "lead load: %d requests claimed, %d reads, %d leads loaded, %d stored meanwhile, %d requests "
            "answered with no load %s, %d failed, %d left after a reclaim",
            report.claimed, report.reads, report.loaded, report.stored, report.answered,
            dict(sorted(report.reasons.items())), report.failed, report.lost,
        )  # fmt: skip
