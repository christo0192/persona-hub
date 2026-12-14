"""The nightly housekeeping step `archive_mirror`: every finished analysis goes to the warehouse
archive, and the ids erased since the last night go to its erased-ids table.

It runs in the nightly housekeeping process, which holds the single-instance lock, after the
night's prunes and before the export and the removal of quiet leads. With HUB_ARCHIVE_MODE:
- off: nothing is read or sent; the step says so.
- dry_run: the same pages and documents as `on` are built, digested and counted (rows, bytes,
  first archive or changed, unchanged); nothing is sent, nothing is marked, nothing is written to
  the database (the counts go to the night's run row only).
- on, but without HUB_BQ_ARCHIVE_CREDENTIALS or without the `archive` object of the private
  sources file: "not configured", said once (the step runs once a night), nothing else.
- on: page by page, in the order `worker.archive_changed` gives ((changed_at, lead_id) after the
  kept position, at most HUB_ARCHIVE_BATCH leads a page and never more than are still allowed
  tonight, HUB_ARCHIVE_NIGHT_MAX):
    1. the page's documents are read (`worker.archive_docs`, one transaction that ends before
       anything is sent) and turned into canonical text and digest (`archive.doc`); a lead whose
       digest equals its mark is unchanged and skipped (it does not count against the night's
       limit); the rest are written as newline-delimited JSON to a spool file (memory stays flat:
       it moves to disk past a few MB), reason `backfill` for a lead never archived and `mirror`
       for one whose document changed;
    2. one load job appends the spool to the snapshot table and is waited for; a failed job, or
       any row error, stops the step: nothing of that page is marked and the kept position does
       not move, so the next night sends the page again;
    3. in one database transaction the page's marks are written (`worker.mark_archived`) and the
       kept position moves to the page's last lead (sync_state housekeeping / archive_mirror).
  A night starts one hour before the kept position, so a change committed late (a user's mark in
  a transaction that began before the last night's read) is still found; the leads re-read there
  are unchanged and skipped. Then the ids erased since the kept erasure position (one hour of
  overlap again; a repeated id is harmless, the latest view hides any listed id) are appended to
  the erased-ids table, in pages, the position moving after each page (housekeeping /
  archive_erased).

A document that does not match the archive's shape is skipped, counted (`invalid`) and fails the
step at the end, after the others were sent. Counts only are logged and stored: no lead id. The
load-job ids (the warehouse's job names, no data) are in the step's counts.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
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

log = get_logger(__name__)

LANE = "housekeeping"
STATE_SOURCE = "archive_mirror"  # the kept position of the changed leads, and the last night's counts
ERASED_SOURCE = "archive_erased"  # the kept position of the erased ids
OVERLAP = timedelta(hours=1)
ERASED_PAGE = 5_000
SPOOL_BYTES = 8 << 20
TIMEOUTS = Timeouts(statement_ms=120_000, lock_ms=5_000, idle_in_transaction_ms=300_000)

_CHANGED = "select lead_id, changed_at, archived_digest from worker.archive_changed(%s, %s, %s)"
_DOCS = "select d.lead_id, d.doc::text from worker.archive_docs(%s) as d"
_MARK = "select worker.mark_archived(%s)"
_ERASED = (
    "select e.lead_id, e.requested_at from worker.erasure_suppression e"
    " where %s::timestamptz is null or (e.requested_at, e.lead_id) > (%s::timestamptz, %s::text)"
    " order by e.requested_at, e.lead_id limit %s"
)

_COUNTS = ("pages", "considered", "sent", "backfill", "mirror", "unchanged", "vanished", "invalid", "bytes")


class MirrorFailed(RuntimeError):
    """Some documents could not be archived (the others were)."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _start(detail: dict[str, Any]) -> tuple[datetime | None, str | None]:
    """Where tonight starts: an hour before the kept position, or the very start."""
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
    spool_bytes: int = SPOOL_BYTES,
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
    return _Night(connect, settings, tables, now, spool_bytes).run()


class _Night:
    def __init__(
        self,
        connect: Callable[[], psycopg.Connection],
        settings: ArchiveSettings,
        tables: ArchiveTables | None,
        now: Callable[[], datetime],
        spool_bytes: int,
    ) -> None:
        self.connect = connect
        self.settings = settings
        self.tables = tables if settings.on else None
        self.now = now
        self.spool_bytes = spool_bytes
        self.counts = dict.fromkeys(_COUNTS, 0)
        self.jobs: list[str] = []
        self.erased = 0
        self.finished = False

    # ------------------------------------------------------------------ the counts
    def summary(self) -> dict[str, Any]:
        c = self.counts
        out: dict[str, Any] = {"mode": self.settings.mode, **c, "finished": self.finished}
        if self.settings.on:
            out["load_jobs"] = list(self.jobs)
            out["erased_sent"] = self.erased
        else:
            out["would_send"] = out.pop("sent")
            out["erased_pending"] = self.erased
        return out

    # ------------------------------------------------------------------ the night
    def run(self) -> dict[str, Any]:
        with self.connect() as conn:
            with transaction(conn):
                state = bookkeeping.get_state(conn, LANE, STATE_SOURCE)
                erased_state = bookkeeping.get_state(conn, LANE, ERASED_SOURCE)
            try:
                if self.tables is not None:
                    self.tables.ready()
                self._changed(conn, state.detail)
                self._erased(conn, erased_state.detail)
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
        verb = "sent" if self.settings.on else "would send"
        log.info(
            "archive %s: %d leads considered in %d pages, %s %d (%d first archive, %d changed), "
            "%d unchanged, %d gone meanwhile, %d invalid, %.1f MB; erased ids %s %d%s",
            self.settings.mode, self.counts["considered"], self.counts["pages"], verb, self.counts["sent"],
            self.counts["backfill"], self.counts["mirror"], self.counts["unchanged"], self.counts["vanished"],
            self.counts["invalid"], self.counts["bytes"] / 1e6, verb, self.erased,
            "" if self.finished else "; more left for the next night",
        )  # fmt: skip
        if self.counts["invalid"]:
            raise MirrorFailed(
                f"archive: {self.counts['invalid']} documents did not match the archive's shape"
            )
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

    # ------------------------------------------------------------------ changed leads
    def _changed(self, conn: psycopg.Connection, kept: dict[str, Any]) -> None:
        after, after_lead = _start(kept)
        while True:
            room = self.settings.night_max - self.counts["sent"]
            if room <= 0:
                return
            with transaction(conn, TIMEOUTS):
                page = conn.execute(_CHANGED, [after, after_lead, min(self.settings.batch, room)]).fetchall()
            if not page:
                self.finished = True
                return
            self.counts["pages"] += 1
            self.counts["considered"] += len(page)
            self._page(conn, page)
            after, after_lead = page[-1][1], page[-1][0]

    def _page(self, conn: psycopg.Connection, page: list[tuple[str, datetime, str | None]]) -> None:
        marked = {lead: digest for lead, _at, digest in page}
        archived_at = self.now()
        marks: list[dict[str, Any]] = []
        seen: set[str] = set()
        spool: IO[bytes] = tempfile.SpooledTemporaryFile(max_size=self.spool_bytes)  # noqa: SIM115
        with spool:
            with transaction(conn, TIMEOUTS), conn.cursor(name="archive_docs") as cur:
                cur.itersize = 50
                cur.execute(_DOCS, [list(marked)])
                for lead_id, text in cur:
                    seen.add(lead_id)
                    try:
                        snap = snapshot_from_text(text)
                        if snap.lead_id != lead_id:
                            raise DocError("corrupt", "the document names another lead")
                    except DocError as exc:
                        self.counts["invalid"] += 1
                        log.error("archive: a document was skipped (%s)", exc.code)
                        continue
                    if snap.content_digest == marked[lead_id]:
                        self.counts["unchanged"] += 1
                        continue
                    reason = "backfill" if marked[lead_id] is None else "mirror"
                    line = ndjson_line(to_row(snap, archived_at, reason))
                    spool.write(line)
                    self.counts["bytes"] += len(line)
                    self.counts[reason] += 1
                    marks.append({
                        "lead_id": lead_id, "archived_at": archive_time(archived_at),
                        "analysed_at": snap.analysed_at, "digest": snap.content_digest,
                    })  # fmt: skip
            self.counts["vanished"] += len(marked) - len(seen)
            if self.tables is None:  # dry run: counted, nothing sent or marked
                self.counts["sent"] += len(marks)
                return
            if marks:
                spool.seek(0)
                self.jobs.append(self.tables.append_snapshots(spool))
        # the load job is DONE: the marks and the position, together
        last_lead, last_at = page[-1][0], page[-1][1]
        with transaction(conn, TIMEOUTS):
            if marks:
                conn.execute(_MARK, [Jsonb(marks)])
            current = bookkeeping.get_state(conn, LANE, STATE_SOURCE)
            position = {"after": last_at.isoformat(), "after_lead": last_lead}
            bookkeeping.put_state(
                conn, LANE, STATE_SOURCE, watermark=last_at, detail={**current.detail, **position}
            )
        self.counts["sent"] += len(marks)

    # ------------------------------------------------------------------ erased ids
    def _erased(self, conn: psycopg.Connection, kept: dict[str, Any]) -> None:
        after, after_lead = _start(kept)
        while True:
            with transaction(conn, TIMEOUTS):
                rows = conn.execute(_ERASED, [after, after, after_lead or "", ERASED_PAGE]).fetchall()
            if not rows:
                return
            self.erased += len(rows)
            last_lead, last_at = rows[-1][0], rows[-1][1]
            if self.tables is not None:
                spool: IO[bytes] = tempfile.SpooledTemporaryFile(max_size=self.spool_bytes)  # noqa: SIM115
                with spool:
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
