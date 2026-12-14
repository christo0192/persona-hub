"""The nightly housekeeping step `archive_mirror`: every finished analysis goes to the warehouse
archive, and the ids erased since the last night go to its erased-ids table.

It runs in the nightly housekeeping process, which holds the single-instance lock, after the
night's prunes and before the export and the removal of quiet leads. With HUB_ARCHIVE_MODE:
- off: nothing is read or sent; the step says so.
- dry_run: the same pages and documents as `on` are built, digested and counted (rows, bytes,
  first archive, changed, stale in the full check, unchanged); nothing is sent, nothing is marked,
  nothing is written to the database (the counts go to the night's run row only).
- on, but without HUB_BQ_ARCHIVE_CREDENTIALS or without the `archive` object of the private
  sources file: "not configured", said once (the step runs once a night), nothing else.
- on, in this order, within the time budget HUB_ARCHIVE_MINUTES and the night's limit
  HUB_ARCHIVE_NIGHT_MAX (leads sent; unchanged leads do not count):
    1. the ids erased after the kept erasure position (sync_state housekeeping /
       archive_erased) are appended to the erased-ids table, in pages, the position moving after
       each page; an id at or below the position is never sent again;
    2. the changed leads, page by page in the order `worker.archive_changed` gives
       ((changed_at, lead_id) after the kept position, at most HUB_ARCHIVE_BATCH leads a page),
       starting one hour before the kept position so that a change committed late (a user's mark
       in a transaction that began before last night's read) is still found;
    3. the full check: one slice of ALL analysed leads (`worker.archive_sweep`: a stable hash of
       the lead id modulo HUB_ARCHIVE_SWEEP_DAYS, the slice picked by the IST day number), so
       every lead is compared with its mark at least once every HUB_ARCHIVE_SWEEP_DAYS nights.
       It catches what the changed_at order cannot see: a writer that moves no stamp, a lead
       first written with an older stamp, items-only leads, deleted rows. A slice cut short by
       the limit or the budget is reported as not finished (`sweep_finished`).
  Each page: the documents are read (`worker.archive_docs`, 50 ids at a time, each read its own
  short transaction that ends before anything is sent) and turned into canonical text and digest
  (`archive.doc`); a lead whose digest equals its mark is unchanged and skipped; the rest are
  written as newline-delimited JSON to a temporary file on disk (memory stays flat; the file is
  removed when closed), reason `backfill` (never archived), `mirror` (changed, found by the
  changed_at order) or `sweep` (found by the full check). One load job appends the file and is
  waited for; a failed job stops the step: nothing of that page is marked and the kept position
  does not move, so the next night sends the page again. Once the job is done, the page's marks
  (`worker.mark_archived`) and the kept position (sync_state housekeeping / archive_mirror; the
  full check keeps none) are written in one transaction.

A lead whose document cannot be built, read or turned into a row is skipped and counted
(`invalid`); the rest of its page goes on and the position moves. The step then ends as failed
with the count, and the full check tries the lead again within HUB_ARCHIVE_SWEEP_DAYS nights. When
the time budget runs out the step stops after the current page (`out_of_time`). Counts only are
logged and stored: no lead id. The load-job ids (the warehouse's job names, no data) are in the
step's counts.
"""

from __future__ import annotations

import tempfile
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import IO, Any

import psycopg
from psycopg.types.json import Jsonb

from hub_worker.archive.doc import DocError, archive_time, canonical, ndjson_line, snapshot_from_text, to_row
from hub_worker.archive.writer import ArchiveTables
from hub_worker.db import bookkeeping
from hub_worker.db.connection import Timeouts, transaction
from hub_worker.logs import get_logger
from hub_worker.retention.settings import ArchiveSettings
from hub_worker.workdays import IST

log = get_logger(__name__)

LANE = "housekeeping"
STATE_SOURCE = "archive_mirror"  # the kept position of the changed leads, and the last night's counts
ERASED_SOURCE = "archive_erased"  # the kept position of the erased ids
OVERLAP = timedelta(hours=1)
ERASED_PAGE = 5_000
DOCS_AT_ONCE = 50  # documents the database builds in one read
TIMEOUTS = Timeouts(statement_ms=120_000, lock_ms=5_000, idle_in_transaction_ms=300_000)

_CHANGED = "select lead_id, changed_at, archived_digest from worker.archive_changed(%s, %s, %s)"
_SWEEP = "select lead_id, archived_digest from worker.archive_sweep(%s, %s, %s, %s)"
_DOCS = "select d.lead_id, d.doc::text from worker.archive_docs(%s) as d"
_MARK = "select worker.mark_archived(%s)"
_ERASED = (
    "select e.lead_id, e.requested_at from worker.erasure_suppression e"
    " where %s::timestamptz is null or (e.requested_at, e.lead_id) > (%s::timestamptz, %s::text)"
    " order by e.requested_at, e.lead_id limit %s"
)

_COUNTS = (
    "pages", "considered", "sent", "backfill", "mirror", "sweep", "unchanged", "vanished", "invalid", "bytes",
    "sweep_checked", "sweep_stale",
)  # fmt: skip
# what a lead whose document could not be built, read or turned into a row raises
_BAD_DOC = (DocError, ValueError, TypeError)


class MirrorFailed(RuntimeError):
    """Some documents could not be archived (the others were)."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def open_spool() -> IO[bytes]:
    """The load file: a real temporary file in the system's temporary directory, opened read-write
    binary (mode rb+, which the library accepts; an in-memory spool reports w+b and is refused),
    removed when closed."""
    return tempfile.TemporaryFile()


def sweep_slice(at: datetime, slices: int) -> int:
    """Tonight's slice of the full check: the IST day number modulo the number of slices."""
    return at.astimezone(IST).date().toordinal() % slices


def _start(detail: dict[str, Any]) -> tuple[datetime | None, str | None]:
    """Where tonight's changed leads start: an hour before the kept position, or the very start."""
    after = detail.get("after")
    if not isinstance(after, str):
        return None, None
    return datetime.fromisoformat(after) - OVERLAP, ""


def run_archive_mirror(
    connect: Callable[[], psycopg.Connection],
    settings: ArchiveSettings,
    tables: ArchiveTables | None,
    *,
    now: Callable[[], datetime] = _utc_now,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """The step. Returns its counts (for sync_run); raises when a page cannot be sent or marked,
    when the tables are not ready, or (at the end) when a document was invalid."""
    if settings.mode == "off":
        log.info("archive: off; nothing read or sent")
        return {"mode": "off"}
    if settings.on and tables is None:
        log.warning("archive: on but not configured (HUB_BQ_ARCHIVE_CREDENTIALS and the archive object of "
                    "sources.json are both needed); nothing read or sent")  # fmt: skip
        return {"mode": "on", "skipped": "not configured"}
    return _Night(connect, settings, tables, now, clock).run()


class _Night:
    def __init__(
        self,
        connect: Callable[[], psycopg.Connection],
        settings: ArchiveSettings,
        tables: ArchiveTables | None,
        now: Callable[[], datetime],
        clock: Callable[[], float],
    ) -> None:
        self.connect = connect
        self.settings = settings
        self.tables = tables if settings.on else None
        self.now = now
        self.clock = clock
        self.deadline = clock() + settings.minutes * 60
        self.counts = dict.fromkeys(_COUNTS, 0)
        self.jobs: list[str] = []
        self.erased = 0
        self.finished = False
        self.sweep_finished = False
        self.out_of_time = False
        self.slices = settings.sweep_days
        self.slice = sweep_slice(now(), self.slices)
        self.counted: set[str] = set()  # dry run only: leads counted already tonight

    # ------------------------------------------------------------------ the counts
    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "mode": self.settings.mode, **self.counts, "finished": self.finished,
            "sweep_slice": self.slice, "sweep_slices": self.slices, "sweep_finished": self.sweep_finished,
            "out_of_time": self.out_of_time,
        }  # fmt: skip
        if self.settings.on:
            out["load_jobs"] = list(self.jobs)
            out["erased_sent"] = self.erased
        else:
            out["would_send"] = out.pop("sent")
            out["erased_pending"] = self.erased
        return out

    def _room(self) -> int:
        return self.settings.night_max - self.counts["sent"]

    def _over(self) -> bool:
        if self.clock() >= self.deadline:
            self.out_of_time = True
        return self.out_of_time

    # ------------------------------------------------------------------ the night
    def run(self) -> dict[str, Any]:
        with self.connect() as conn:
            with transaction(conn):
                state = bookkeeping.get_state(conn, LANE, STATE_SOURCE)
                erased_state = bookkeeping.get_state(conn, LANE, ERASED_SOURCE)
            try:
                if self.tables is not None:
                    self.tables.ready()
                self._erased(conn, erased_state.detail)
                self._changed(conn, state.detail)
                self._sweep(conn)
            except Exception as exc:
                out = {**self.summary(), "failed": type(exc).__name__}
                log.error(
                    "archive: stopped by %s after %d leads sent in %d load jobs; the counts so far are kept",
                    type(exc).__name__, self.counts["sent"], len(self.jobs),
                )  # fmt: skip
                self._record(conn, out)
                raise
            out = self.summary()
            self._record(conn, out)
        c, verb = self.counts, ("sent" if self.settings.on else "would send")
        log.info(
            "archive %s: %d leads considered in %d pages, %s %d (%d first archive, %d changed, %d found by "
            "the full check of slice %d of %d: %d checked%s), %d unchanged, %d gone meanwhile, %d invalid, "
            "%.1f MB; erased ids %s %d%s%s",
            self.settings.mode, c["considered"], c["pages"], verb, c["sent"], c["backfill"], c["mirror"],
            c["sweep"], self.slice + 1, self.slices, c["sweep_checked"],
            "" if self.sweep_finished else ", slice not finished", c["unchanged"], c["vanished"],
            c["invalid"],
            c["bytes"] / 1e6, verb, self.erased, "" if self.finished else "; more changed leads left",
            "; time budget used up" if self.out_of_time else "",
        )  # fmt: skip
        if c["invalid"]:
            raise MirrorFailed(f"archive: {c['invalid']} documents could not be archived")
        return out

    def _record(self, conn: psycopg.Connection, out: dict[str, Any]) -> None:
        """The night's counts beside the kept position (on only: a dry run writes nothing)."""
        if not self.settings.on:
            return
        try:
            with transaction(conn):
                current = bookkeeping.get_state(conn, LANE, STATE_SOURCE)
                stamp = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
                position = {k: current.detail[k] for k in ("after", "after_lead") if k in current.detail}
                night = {**out, "at": stamp.isoformat()}
                bookkeeping.put_state(
                    conn, LANE, STATE_SOURCE, watermark=current.watermark, detail={**position, "night": night}
                )
        except Exception as exc:  # the connection may be gone; the log line stays
            log.warning("archive: the counts could not be recorded (%s)", type(exc).__name__)

    # ------------------------------------------------------------------ erased ids
    def _erased(self, conn: psycopg.Connection, kept: dict[str, Any]) -> None:
        raw = kept.get("after")
        after = datetime.fromisoformat(raw) if isinstance(raw, str) else None
        after_lead = str(kept.get("after_lead") or "")
        while True:
            with transaction(conn, TIMEOUTS):
                rows = conn.execute(_ERASED, [after, after, after_lead, ERASED_PAGE]).fetchall()
            if not rows:
                return
            self.erased += len(rows)
            last_lead, last_at = rows[-1][0], rows[-1][1]
            if self.tables is not None:
                with open_spool() as spool:
                    for lead_id, at in rows:
                        spool.write(
                            canonical({"lead_id": lead_id, "erased_at": archive_time(at)}).encode("ascii")
                        )
                        spool.write(b"\n")
                    spool.seek(0)
                    self.jobs.append(self.tables.append_erased(spool))
                with transaction(conn, TIMEOUTS):
                    position = {"after": last_at.isoformat(), "after_lead": last_lead}
                    bookkeeping.put_state(conn, LANE, ERASED_SOURCE, watermark=last_at, detail=position)
            if len(rows) < ERASED_PAGE:
                return
            after, after_lead = last_at, last_lead

    # ------------------------------------------------------------------ changed leads
    def _changed(self, conn: psycopg.Connection, kept: dict[str, Any]) -> None:
        after, after_lead = _start(kept)
        while self._room() > 0 and not self._over():
            with transaction(conn, TIMEOUTS):
                page = conn.execute(
                    _CHANGED, [after, after_lead, min(self.settings.batch, self._room())]
                ).fetchall()
            if not page:
                self.finished = True
                return
            after, after_lead = page[-1][1], page[-1][0]
            self._page(conn, [(lead, digest) for lead, _at, digest in page], sweep=False,
                       position=(after, after_lead))  # fmt: skip

    # ------------------------------------------------------------------ the full check
    def _sweep(self, conn: psycopg.Connection) -> None:
        after: str | None = None
        while self._room() > 0 and not self._over():
            with transaction(conn, TIMEOUTS):
                page = conn.execute(
                    _SWEEP, [self.slices, self.slice, after, min(self.settings.batch, self._room())]
                ).fetchall()
            if not page:
                self.sweep_finished = True
                return
            after = page[-1][0]
            self._page(conn, [(lead, digest) for lead, digest in page], sweep=True, position=None)

    # ------------------------------------------------------------------ one page
    def _page(
        self,
        conn: psycopg.Connection,
        page: Sequence[tuple[str, str | None]],
        *,
        sweep: bool,
        position: tuple[datetime, str] | None,
    ) -> None:
        self.counts["pages"] += 1
        self.counts["considered"] += len(page)
        marked = {lead: digest for lead, digest in page if not (sweep and lead in self.counted)}
        archived_at = self.now()
        marks: list[dict[str, Any]] = []
        ids = list(marked)
        with open_spool() as spool:
            for start in range(0, len(ids), DOCS_AT_ONCE):
                chunk = ids[start : start + DOCS_AT_ONCE]
                with transaction(conn, TIMEOUTS):
                    rows = conn.execute(_DOCS, [chunk]).fetchall()
                self.counts["vanished"] += len(chunk) - len(rows)
                if sweep:
                    self.counts["sweep_checked"] += len(rows)
                for lead_id, text in rows:
                    try:
                        snap = snapshot_from_text(text)
                        if snap.lead_id != lead_id:
                            raise DocError("corrupt", "the document names another lead")
                        if snap.content_digest == marked[lead_id]:
                            self.counts["unchanged"] += 1
                            continue
                        reason = "sweep" if sweep else ("backfill" if marked[lead_id] is None else "mirror")
                        line = ndjson_line(to_row(snap, archived_at, reason))
                    except _BAD_DOC as exc:
                        self.counts["invalid"] += 1
                        log.error(
                            "archive: a document was skipped (%s)", getattr(exc, "code", type(exc).__name__)
                        )
                        continue
                    spool.write(line)
                    self.counts["bytes"] += len(line)
                    self.counts[reason] += 1
                    if sweep:
                        self.counts["sweep_stale"] += 1
                    marks.append({
                        "lead_id": lead_id, "archived_at": archive_time(archived_at),
                        "analysed_at": snap.analysed_at, "digest": snap.content_digest,
                    })  # fmt: skip
            if self.tables is None:  # dry run: counted, nothing sent or marked
                self.counts["sent"] += len(marks)
                self.counted.update(m["lead_id"] for m in marks)
                return
            if marks:
                spool.seek(0)
                self.jobs.append(self.tables.append_snapshots(spool))
        # the load job is DONE: the marks and the position, together
        with transaction(conn, TIMEOUTS):
            if marks:
                conn.execute(_MARK, [Jsonb(marks)])
            if position is not None:
                current = bookkeeping.get_state(conn, LANE, STATE_SOURCE)
                at, lead = position
                bookkeeping.put_state(
                    conn, LANE, STATE_SOURCE, watermark=at,
                    detail={**current.detail, "after": at.isoformat(), "after_lead": lead},
                )  # fmt: skip
        self.counts["sent"] += len(marks)
