"""The nightly housekeeping step `archive_mirror`: every finished analysis goes to the warehouse
archive, and the ids erased since the last night go to its erased-ids table.

It runs in the nightly housekeeping process, which holds the single-instance lock, after the
night's prunes and before the export and the removal of quiet leads. With HUB_ARCHIVE_MODE:
- off: nothing is read or sent; the step says so.
- dry_run: the same checks and documents as `on` are read, digested and counted (rows, bytes,
  documents read, first archive, changed, unchanged); nothing is sent, nothing is marked, nothing
  is written to the database (the counts go to the night's run row only).
- on, but without HUB_BQ_ARCHIVE_CREDENTIALS or without the `archive` object of the private
  sources file: "not configured", said once (the step runs once a night), nothing else.
- on, in this order, within the time budget HUB_ARCHIVE_MINUTES and the night's limit
  HUB_ARCHIVE_NIGHT_MAX (leads SENT; checking a lead costs nothing against it):
    1. erased ids: those requested after the start of the previous run minus one hour (kept in
       sync_state housekeeping / archive_erased) are appended to the erased-ids table, so an
       erasure whose transaction committed late is still sent; an id inside that hour may be
       sent twice, which the latest view tolerates, and a quiet night sends nothing;
    2. the full check, with at most half of the time budget: one slice of ALL analysed leads
       (`worker.archive_sweep`: a stable hash of the lead id modulo HUB_ARCHIVE_SWEEP_DAYS, the
       slice picked by the IST day number). The database compares each lead's document digest
       with its mark itself and returns only the leads that differ or have no mark, so an
       unchanged lead is never downloaded. It catches what the change times cannot see (a writer
       that moves no stamp, a lead first written with an older stamp, items-only leads, deleted
       rows). It has its own error handling: when it fails, the changed leads still run and the
       night ends failed (`failed_in: full_check`). Each database call compares SWEEP_CHECK leads.
       A slice cut short resumes after the last lead whose page was sent and marked, the next time
       it comes up (a change of HUB_ARCHIVE_SWEEP_DAYS starts every slice clean); each slice's
       last completed day is kept, and `sweep_overdue` counts the slices not completed within
       twice HUB_ARCHIVE_SWEEP_DAYS days (one warning line, the step does not fail for it);
    3. the changed leads, page by page in the order `worker.archive_changed` gives
       ((changed_at, lead_id) after the kept position, at most HUB_ARCHIVE_BATCH a page),
       starting one hour before the kept position so that a change committed late is still
       found; the database says which listed leads differ from their mark, and only those are
       downloaded.
  Each page: the documents that differ are read (`worker.archive_docs`, 50 ids at a time, each
  read its own short transaction that ends before anything is sent; `docs_read` counts them) and
  turned into canonical text and digest (`archive.doc`), written as newline-delimited JSON to a
  temporary file on disk (removed when closed), reason `backfill` (no mark yet, whichever path
  finds it), `mirror` (found by the change times) or `sweep` (found by the full check). One load
  job appends the file and is waited for; a failed job stops the step: nothing of that page is
  marked and no position moves, so the next night sends it again. Once the job is done the
  page's marks (`worker.mark_archived`: both digests) and the positions (sync_state housekeeping
  / archive_mirror) are written in one transaction.

The documents sent in one UTC day (one day partition of the archive) are kept under a quarter of
HUB_BQ_ARCHIVE_QUERY_MAX_BYTES, so one read-back query of that day always fits its cap: of a page
that would pass that sum, the leads that still fit go, in order, the night stops sending
(`stopped: day_bytes`) and the position stays just behind the last lead sent, so the rest goes the
next night. When nothing was sent yet in the UTC day, at least one document goes, even one above
the limit (`oversize`), so the mirror never stalls. The sum is kept in
the state row (`day_bytes`), so a second run on the same UTC day continues it.

A lead whose document cannot be built, read or turned into a row is skipped and counted
(`invalid`, by reason code; one log line per code, the first unexpected error with its
traceback); the rest of its page goes on and the position moves. The night then records
`failed` and ends as failed; the full check tries the lead again within HUB_ARCHIVE_SWEEP_DAYS
nights. When the time budget runs out the step stops after the current page (`out_of_time`).
Counts only are logged and stored: no lead id. The load-job ids (the warehouse's job names, no
data) are in the step's counts.
"""

from __future__ import annotations

import hashlib
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import IO, Any

import psycopg
from psycopg.types.json import Jsonb

from hub_worker.archive.doc import DocError, archive_time, canonical, ndjson_line, snapshot_from_text, to_row
from hub_worker.archive.writer import ArchiveExpiring, ArchiveLoadFailed, ArchiveTables
from hub_worker.db import bookkeeping
from hub_worker.db.connection import Timeouts, transaction
from hub_worker.logs import get_logger
from hub_worker.retention.settings import ArchiveSettings
from hub_worker.workdays import IST

log = get_logger(__name__)

LANE = "housekeeping"
STATE_SOURCE = "archive_mirror"  # the positions, the full check's progress and the last night's counts
ERASED_SOURCE = "archive_erased"  # where the next erased-ids read starts
OVERLAP = timedelta(hours=1)
ERASED_PAGE = 5_000
DOCS_AT_ONCE = 50  # documents the database builds in one read
SWEEP_CHECK = 100  # leads the database compares in one full-check call (far from the statement limit)
TIMEOUTS = Timeouts(statement_ms=120_000, lock_ms=5_000, idle_in_transaction_ms=300_000)

_CHANGED = "select lead_id, changed_at, archived_digest, stale from worker.archive_changed(%s, %s, %s)"
_SWEEP = "select worker.archive_sweep(%s, %s, %s, %s)"
_DOCS = "select d.lead_id, d.doc::text from worker.archive_docs(%s) as d"
_MARK = "select worker.mark_archived(%s)"
_NOW = "select now()"
_ERASED = (
    "select e.lead_id, e.requested_at from worker.erasure_suppression e"
    " where (e.requested_at, e.lead_id) > (%s::timestamptz, %s::text)"
    " order by e.requested_at, e.lead_id limit %s"
)
_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)

_COUNTS = (
    "pages", "considered", "docs_read", "sent", "backfill", "mirror", "sweep", "unchanged", "vanished",
    "invalid", "bytes", "sweep_checked", "sweep_stale", "oversize",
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


def db_digest(doc_text: str) -> str:
    """The database's digest of a document: SHA-256 of its jsonb text as the database sent it
    (what private.archive_db_digest computes)."""
    return hashlib.sha256(doc_text.encode("utf-8")).hexdigest()


def overdue_slices(sweep: dict[str, Any], slices: int, today: date) -> int:
    """Slices whose last completion (or, never completed, the first night of the full check) is
    more than twice `slices` days ago."""
    done = sweep.get("done") or {}
    since = date.fromisoformat(str(sweep.get("since") or today.isoformat()))
    n = 0
    for s in range(slices):
        raw = done.get(str(s))
        last = date.fromisoformat(raw) if isinstance(raw, str) else since
        if (today - last).days > 2 * slices:
            n += 1
    return n


def _failure(exc: BaseException) -> dict[str, Any]:
    """What a failed night's row says about the error: its class, and a load job's id and reason
    codes (no table or row text)."""
    out: dict[str, Any] = {"failed": type(exc).__name__}
    if isinstance(exc, ArchiveLoadFailed):
        out["failed_job"], out["failed_reasons"] = exc.job_id, list(exc.reasons)
    return out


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
        start = clock()
        self.deadline = start + settings.minutes * 60
        self.sweep_deadline = start + settings.minutes * 30  # the full check: half the budget at most
        self.counts = dict.fromkeys(_COUNTS, 0)
        self.invalid_codes: Counter[str] = Counter()
        self.unexpected_logged = False
        self.jobs: list[str] = []
        self.erased = 0
        self.finished = False
        self.sweep_finished = False
        self.out_of_time = False
        self.slices = settings.sweep_days
        tonight = now()
        self.today = tonight.astimezone(IST).date()
        self.slice = sweep_slice(tonight, self.slices)
        self.overdue = 0
        self.sweep: dict[str, Any] = {}  # the full check's progress (kept in the state row)
        self.counted: set[str] = set()  # dry run only: leads counted already tonight (nothing is marked)
        # the documents sent in the current UTC day, kept in the state row so a second run of the
        # same UTC day continues the sum; at most a quarter of the read-back query cap a day
        self.day_cap = settings.query_max_bytes // 4
        self.day_bytes: dict[str, Any] = {}
        self.day_stopped = False

    # ------------------------------------------------------------------ the counts
    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "mode": self.settings.mode, **self.counts, "finished": self.finished,
            "sweep_slice": self.slice, "sweep_slices": self.slices, "sweep_finished": self.sweep_finished,
            "sweep_overdue": self.overdue, "out_of_time": self.out_of_time,
            "day_bytes": int(self.day_bytes.get("bytes", 0) or 0),
        }  # fmt: skip
        if self.invalid_codes:
            out["invalid_codes"] = dict(sorted(self.invalid_codes.items()))
        if self.day_stopped:
            out["stopped"] = "day_bytes"
        if self.settings.on:
            out["load_jobs"] = list(self.jobs)
            out["erased_sent"] = self.erased
        else:
            out["would_send"] = out.pop("sent")
            out["erased_pending"] = self.erased
        return out

    def _room(self) -> int:
        if self.day_stopped:
            return 0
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
            self.sweep = dict(state.detail.get("sweep") or {})
            self.day_bytes = dict(state.detail.get("day_bytes") or {})
            if self.sweep.get("slices") != self.slices:  # another number of slices: start the check clean
                self.sweep = {"slices": self.slices, "since": self.today.isoformat()}
            sweep_failed: Exception | None = None
            try:
                if self.tables is not None:
                    try:
                        self.tables.ready()
                    except ArchiveExpiring as exc:  # rows could vanish: nothing is sent
                        log.error("archive: refused: %s", exc)
                        raise
                self._erased(conn, erased_state.detail)
                try:
                    self._full_check(conn)
                except Exception as exc:  # the changed leads still go tonight; the night ends failed
                    sweep_failed = exc
                    self.overdue = overdue_slices(self.sweep, self.slices, self.today)
                    log.error("archive: the full check stopped (%s); the changed leads still run",
                              type(exc).__name__)  # fmt: skip
                self._changed(conn, state.detail)
            except Exception as exc:
                out = {**self.summary(), **_failure(exc)}
                if sweep_failed is not None:
                    out["full_check_failed"] = type(sweep_failed).__name__
                log.error(
                    "archive: stopped by %s after %d leads sent in %d load jobs; the counts so far are kept",
                    type(exc).__name__, self.counts["sent"], len(self.jobs),
                )  # fmt: skip
                self._log_invalid()
                self._record(conn, out)
                raise
            out = self.summary()
            if self.counts["invalid"]:
                out["failed"] = "MirrorFailed"
            if sweep_failed is not None:
                out.update(_failure(sweep_failed), failed_in="full_check")
            self._record(conn, out)
        self._log_night()
        if sweep_failed is not None:
            raise sweep_failed
        if self.counts["invalid"]:
            raise MirrorFailed(f"archive: {self.counts['invalid']} documents could not be archived")
        return out

    def _log_invalid(self) -> None:
        for code, n in sorted(self.invalid_codes.items()):
            log.error("archive: %d documents skipped (%s)", n, code)

    def _log_night(self) -> None:
        c, verb = self.counts, ("sent" if self.settings.on else "would send")
        log.info(
            "archive %s: %s %d (%d first archive, %d changed, %d by the full check of slice %d of %d, %d "
            "checked%s); %d documents read, %d unchanged, %d gone meanwhile, %d invalid, %.1f MB; erased ids "
            "%s %d%s%s",
            self.settings.mode, verb, c["sent"], c["backfill"], c["mirror"], c["sweep"], self.slice + 1,
            self.slices, c["sweep_checked"], "" if self.sweep_finished else ", slice not finished",
            c["docs_read"], c["unchanged"], c["vanished"], c["invalid"], c["bytes"] / 1e6, verb, self.erased,
            "" if self.finished else "; more changed leads left",
            "; time budget used up" if self.out_of_time else "",
        )  # fmt: skip
        self._log_invalid()
        if self.overdue:
            log.warning("archive: the full check is behind: %d of %d slices not completed within %d days",
                        self.overdue, self.slices, 2 * self.slices)  # fmt: skip

    def _record(self, conn: psycopg.Connection, out: dict[str, Any]) -> None:
        """The night's counts beside the positions (on only: a dry run writes nothing)."""
        if not self.settings.on:
            return
        try:
            with transaction(conn):
                current = bookkeeping.get_state(conn, LANE, STATE_SOURCE)
                stamp = conn.execute(_NOW).fetchone()[0]  # type: ignore[index]
                kept = {k: v for k, v in current.detail.items() if k != "night"}
                kept["sweep"] = self.sweep
                bookkeeping.put_state(conn, LANE, STATE_SOURCE, watermark=current.watermark,
                                      detail={**kept, "night": {**out, "at": stamp.isoformat()}})  # fmt: skip
        except Exception as exc:  # the connection may be gone; the log line stays
            log.warning("archive: the counts could not be recorded (%s)", type(exc).__name__)

    # ------------------------------------------------------------------ erased ids
    def _erased(self, conn: psycopg.Connection, kept: dict[str, Any]) -> None:
        with transaction(conn):
            started = conn.execute(_NOW).fetchone()[0]  # type: ignore[index]
        raw = kept.get("since")
        after, after_lead = (datetime.fromisoformat(raw) if isinstance(raw, str) else _EPOCH), ""
        while True:
            with transaction(conn, TIMEOUTS):
                rows = conn.execute(_ERASED, [after, after_lead, ERASED_PAGE]).fetchall()
            if rows:
                self.erased += len(rows)
                if self.tables is not None:
                    with open_spool() as spool:
                        for lead_id, at in rows:
                            line = canonical({"lead_id": lead_id, "erased_at": archive_time(at)})
                            spool.write(line.encode("ascii") + b"\n")
                        spool.seek(0)
                        self.jobs.append(self.tables.append_erased(spool))
            if len(rows) < ERASED_PAGE:
                break
            after, after_lead = rows[-1][1], rows[-1][0]
        if self.tables is not None:  # every id requested after it was sent: the next run starts here
            since = started - OVERLAP
            with transaction(conn, TIMEOUTS):
                bookkeeping.put_state(conn, LANE, ERASED_SOURCE, watermark=since,
                                      detail={"since": since.isoformat()})  # fmt: skip

    # ------------------------------------------------------------------ the full check
    def _full_check(self, conn: psycopg.Connection) -> None:
        key = str(self.slice)
        resume: dict[str, str] = dict(self.sweep.get("resume") or {})
        after = resume.get(key)
        while True:
            if self._room() <= 0 or self._over() or self.clock() >= self.sweep_deadline:
                break
            with transaction(conn, TIMEOUTS):
                got = conn.execute(_SWEEP, [self.slices, self.slice, after, SWEEP_CHECK]).fetchone()[0]  # type: ignore[index]
            got = dict(got or {})
            checked = int(got.get("checked") or 0)
            if checked == 0:
                self.sweep_finished = True
                break
            self.counts["sweep_checked"] += checked
            stale = [(str(s["lead_id"]), bool(s["marked"])) for s in got.get("stale") or []]
            room = self._room()
            cut = len(stale) > room
            send = stale[:room] if cut else stale
            after = send[-1][0] if cut else str(got["last_lead"])
            moved = {**resume, key: after}
            self.counts["sweep_stale"] += len(send)
            # the resume point moves only with the page's marks, after its load job is done
            complete, last = self._page(
                conn, send, path="sweep", position={"sweep": {**self.sweep, "resume": moved}},
                position_at=lambda lead, resume=resume: {
                    "sweep": {**self.sweep, "resume": {**resume, key: lead}}},
            )  # fmt: skip
            if not complete:  # the day's byte limit: just behind the last lead sent, if any
                if last is not None:
                    resume = {**resume, key: last}
                    self.sweep["resume"] = resume
                break
            resume = moved
            self.sweep["resume"] = resume
            if cut:
                break
            if checked < SWEEP_CHECK:  # the slice's last leads: done, no need to ask again
                self.sweep_finished = True
                break
        if self.sweep_finished:
            resume.pop(key, None)
            done = dict(self.sweep.get("done") or {})
            done[key] = self.today.isoformat()
            self.sweep.update(resume=resume, done=done)
        self.overdue = overdue_slices(self.sweep, self.slices, self.today)

    # ------------------------------------------------------------------ changed leads
    def _changed(self, conn: psycopg.Connection, kept: dict[str, Any]) -> None:
        raw = kept.get("after")
        after, after_lead = (
            (datetime.fromisoformat(raw) - OVERLAP, "") if isinstance(raw, str) else (None, None)
        )
        while self._room() > 0 and not self._over():
            with transaction(conn, TIMEOUTS):
                page = conn.execute(
                    _CHANGED, [after, after_lead, min(self.settings.batch, self._room())]
                ).fetchall()
            if not page:
                self.finished = True
                return
            after, after_lead = page[-1][1], page[-1][0]
            stale = [(lead, digest is not None) for lead, _at, digest, is_stale in page if is_stale]
            self.counts["unchanged"] += len(page) - len(stale)
            position = {"after": after.isoformat(), "after_lead": after_lead}
            changed_of = {lead: at for lead, at, _digest, _stale in page}
            complete, _last = self._page(
                conn, stale, path="mirror", position=position, listed=len(page),
                position_at=lambda lead, changed_of=changed_of: {
                    "after": changed_of[lead].isoformat(), "after_lead": lead},
            )  # fmt: skip
            if not complete:
                return

    # ------------------------------------------------------------------ one page
    def _page(
        self,
        conn: psycopg.Connection,
        leads: Sequence[tuple[str, bool]],
        *,
        path: str,
        position: dict[str, Any],
        position_at: Callable[[str], dict[str, Any]],
        listed: int | None = None,
    ) -> tuple[bool, str | None]:
        """Read, build and send the documents of `leads` ((lead id, has a mark), in the page's
        order), then write their marks and `position` (merged into the state row) together.

        The UTC day's byte limit: the leads that still fit are sent, in order, and the page stops
        at the first that would pass it; its position is then `position_at(last lead sent)`, just
        behind it, and the night stops sending. When nothing was sent yet this UTC day, at least one
        document goes, even one above the limit (`oversize`). Returns (the whole page went, the last
        lead sent when it did not)."""
        self.counts["pages"] += 1
        self.counts["considered"] += len(leads) if listed is None else listed
        marked = {lead: has_mark for lead, has_mark in leads if lead not in self.counted}
        order = {lead: i for i, (lead, _m) in enumerate(leads)}
        archived_at = self.now()
        built: list[tuple[int, str, bytes, dict[str, Any], str, int]] = []
        invalid: list[tuple[int, BaseException]] = []
        ids = list(marked)
        for start in range(0, len(ids), DOCS_AT_ONCE):
            chunk = ids[start : start + DOCS_AT_ONCE]
            with transaction(conn, TIMEOUTS):
                rows = conn.execute(_DOCS, [chunk]).fetchall()
            self.counts["docs_read"] += len(rows)
            self.counts["vanished"] += len(chunk) - len(rows)
            for lead_id, text in rows:
                reason = path if marked[lead_id] else "backfill"
                try:
                    snap = snapshot_from_text(text)
                    if snap.lead_id != lead_id:
                        raise DocError("corrupt", "the document names another lead")
                    line = ndjson_line(to_row(snap, archived_at, reason))
                except _BAD_DOC as exc:
                    invalid.append((order[lead_id], exc))
                    continue
                mark = {
                    "lead_id": lead_id, "archived_at": archive_time(archived_at),
                    "analysed_at": snap.analysed_at, "digest": snap.content_digest,
                    "db_digest": db_digest(text),
                }  # fmt: skip
                built.append((order[lead_id], lead_id, line, mark, reason, len(snap.doc_json)))
        built.sort()
        day = archived_at.astimezone(UTC).date().isoformat()
        used = int(self.day_bytes.get("bytes", 0) or 0) if self.day_bytes.get("day") == day else 0
        take = built
        if self.tables is not None:  # the day's byte limit (a dry run sends nothing, so has none)
            take, total = [], used
            for item in built:
                size = item[5]
                if total + size > self.day_cap:
                    if take or total > 0:
                        break
                    self.counts["oversize"] += 1  # the first document of the day, alone above the limit
                    log.warning("archive: one document is larger than a quarter of "
                                "HUB_BQ_ARCHIVE_QUERY_MAX_BYTES; sent alone (oversize)")  # fmt: skip
                take.append(item)
                total += size
                if total > self.day_cap:
                    break
        complete = len(take) == len(built)
        last = take[-1][1] if take and not complete else None
        if not complete:
            self.day_stopped = True
            log.warning("archive: the documents sent this UTC day reach a quarter of "
                        "HUB_BQ_ARCHIVE_QUERY_MAX_BYTES; the rest goes the next night "
                        "(stopped: day_bytes)")  # fmt: skip
            if not take:  # nothing of this page fits today: nothing sent, no position moved
                return False, None
            position = position_at(last)  # type: ignore[arg-type]
        cut = take[-1][0] if not complete else len(leads)
        for at, exc in invalid:
            if at <= cut:  # those behind the cut are tried again with the rest
                self._invalid(exc)
        marks = [item[3] for item in take]
        doc_bytes = sum(item[5] for item in take)
        for item in take:
            self.counts[item[4]] += 1
        with open_spool() as spool:
            for item in take:
                spool.write(item[2])
            self.counts["bytes"] += spool.tell()
            if self.tables is None:  # dry run: counted, nothing sent or marked
                self.counts["sent"] += len(marks)
                self.counted.update(m["lead_id"] for m in marks)
                return True, None
            if marks:
                spool.seek(0)
                self.jobs.append(self.tables.append_snapshots(spool))
                self.day_bytes = {"day": day, "bytes": used + doc_bytes}
                position = {**position, "day_bytes": self.day_bytes}
        # the load job is DONE: the marks and the position, together
        with transaction(conn, TIMEOUTS):
            if marks:
                conn.execute(_MARK, [Jsonb(marks)])
            current = bookkeeping.get_state(conn, LANE, STATE_SOURCE)
            watermark = (
                datetime.fromisoformat(position["after"]) if "after" in position else current.watermark
            )
            bookkeeping.put_state(conn, LANE, STATE_SOURCE, watermark=watermark,
                                  detail={**current.detail, **position})  # fmt: skip
        self.counts["sent"] += len(marks)
        return complete, last

    def _invalid(self, exc: BaseException) -> None:
        code = exc.code if isinstance(exc, DocError) else type(exc).__name__
        self.counts["invalid"] += 1
        self.invalid_codes[code] += 1
        if isinstance(exc, TypeError) and not self.unexpected_logged:
            self.unexpected_logged = True
            log.error("archive: an unexpected error while building a document (logged once a night)",
                      exc_info=exc)  # fmt: skip
