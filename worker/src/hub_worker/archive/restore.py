"""The restore: a lead removed with its analysis that the facts sync stored again gets that analysis
back from the warehouse archive, before any new transcript of it may be queued.

Where it runs: in the service's facts loop, right after `run_facts_sync` (which marks such a lead's
removal record pending, `worker.restore_mark_pending`, in its write transaction) and before the
poller re-checks its open rows, under the same facts lock. While a lead's restore is pending the
poller holds its transcripts (`pending_lead`, reason `restore_pending`), so a new call is never
analysed against an empty state while a restore is still possible. The restore never starts a model
run and never reads a transcript: it only reads `doc_json` of the archive row and writes rows back.

One pass (`restore_pending`):
1. Pending restores asked more than HUB_RESTORE_WAIT_HOURS ago fail as `wait_expired`
   (`worker.restore_expire`), so the transcripts they hold go on; this runs in every mode.
2. HUB_RESTORE_MODE=hold: nothing is read (the leads stay pending until the wait runs out). No
   archive configured: the same, said once a run.
3. At most HUB_RESTORE_BATCH pending records, fewest tries first and then oldest asked (a lead
   that keeps failing never blocks the others), within HUB_RESTORE_DAY_MAX restores an IST day
   (counted in sync_state facts / restore), grouped by the day partition of their mark. One
   archive read per day and at most 1000 leads (`archive.reader.fetch`: exactly the row each record
   points to, by lead and content digest, on the day account's `archive` allowance), within
   PASS_SECONDS (the pass holds the facts lock): the time is checked between reads, and the leads
   not read wait for the next pass.
   - The day's allowance is used up or cannot be read: the pass stops, the leads wait, no try is
     counted (the next facts run tries again).
   - Any other read error, a read refused for size included (`read_too_large`: the per-query cap is
     too low for that day's partition; /healthz says so): each lead of that read counts one try
     (`restore_tries`, with the error) and STAYS pending, its transcripts held, until the one wait,
     HUB_RESTORE_WAIT_HOURS, runs out. Tries only order the queue. The other days go on.
   - Per lead, a definite answer fails the restore at once: no row: failed `archive_row_missing`
     (an error: the proof found it before the removal). The row is checked before anything is
     written: its content digest is the record's (`digest_mismatch`), the SHA-256 of its `doc_json`
     is that digest (`corrupt`), the document parses, is of a schema version this code reads
     (`schema_unknown`) and validates, and names the lead (`corrupt`). Then
     `worker.restore_lead_analysis`, in the lead's own transaction, with the archived text: the
     database checks its SHA-256 against the record again before parsing it, and puts every analysis
     row back atomically or writes nothing (its refusals, such as `conflict` when the lead already
     has analysis, fail the restore with that code; a row the database rejects fails it as
     `rejected`). A restore that is not exact (calls missing, events skipped, a call moved on) keeps
     its record as `partial`, with what was left out.
4. The counts (restored, exact, partial, failed by reason, rows per table, calls missing) go to the
   facts run's log and to sync_state facts / restore. No lead id is logged or stored.

`restore_one` is the manual command (`python -m hub_worker --restore-lead <id>`): the same checks
and the same database function for one stored lead whose restore is pending or failed; it refuses
while the lead has any analysis (merging is out of scope). For a `partial` record it does nothing
(`partial`): its rows are already in place and what was left out cannot be put back without the
missing calls; the record stays for Ops and is replaced when the lead is removed again.

`drop_one` (`python -m hub_worker --restore-drop <id>`) gives up a failed or partial restore of a
stored lead: its removal record and text-free exchanges are deleted (the archive row stays).
"""

from __future__ import annotations

import hashlib
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol

import psycopg

from hub_worker.archive.doc import DocError, canonical, parse_doc, upgrade, validate
from hub_worker.archive.reader import id_groups
from hub_worker.db import bookkeeping
from hub_worker.db.connection import Timeouts, transaction
from hub_worker.logs import get_logger
from hub_worker.retention.settings import RestoreSettings
from hub_worker.sources.bq_runner import BytesCapExceeded, DayAccountUnavailable, TotalBytesCapExceeded
from hub_worker.workdays import IST

log = get_logger(__name__)

STATE_LANE = "facts"
STATE_SOURCE = "restore"  # sync_state facts / restore: today's restores and the last pass's counts
TIMEOUTS = Timeouts(statement_ms=120_000, lock_ms=5_000, idle_in_transaction_ms=300_000)
PASS_SECONDS = 180  # the most a pass reads for: it holds the facts lock

_EXPIRE = "select worker.restore_expire(%s)"
_LIST = "select lead_id, archived_at, content_digest, restore_tries from worker.restore_pending_list(%s)"
_ONE = "select lead_id, archived_at, content_digest, restore_state from worker.restore_record(%s)"
_RESULT = "select worker.restore_result(%s, %s, %s)"
_RESTORE = "select worker.restore_lead_analysis(%s, %s)"
_COUNTS = "select worker.retired_counts(false)"

ROW_KEYS = (
    "lead_insight", "lead_persona", "call_analysis", "calls_updated", "lead_item", "objection_exchange",
    "advisor_factor", "promise", "persona_events",
)  # fmt: skip
# refusals that mean the record changed under us (nothing to record): the lead was removed again or
# its restore already resolved
_NOT_OURS = ("not_pending", "lead_missing")


class FetchReader(Protocol):
    """The warehouse fetch query (hub_worker.archive.reader.ArchiveReader.fetch)."""

    def fetch(self, wanted: Mapping[str, str], day: date) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class Record:
    lead_id: str
    archived_at: datetime
    digest: str
    tries: int = 0


def mark_day(at: datetime) -> date:
    """The warehouse day partition of a load time (its UTC date)."""
    return at.astimezone(UTC).date()


def checked_doc(lead_id: str, record_digest: str, row: Any) -> str:
    """The archived document text, after every check that needs no database: raises
    DocError(digest_mismatch | corrupt | schema_unknown). The text is returned as archived: the
    database checks its digest again."""
    if str(row.content_digest) != record_digest:
        raise DocError("digest_mismatch", "the row was written with another digest than the record's")
    text = str(row.doc_json)
    try:
        held = hashlib.sha256(text.encode("ascii")).hexdigest()
    except UnicodeEncodeError as exc:
        raise DocError("corrupt", "the document text is not the canonical ASCII text") from exc
    if held != record_digest:
        raise DocError("corrupt", "the document text does not hash to its digest")
    try:
        doc = parse_doc(text)
    except DocError:
        raise
    except ValueError as exc:
        raise DocError("corrupt", "the document text is not JSON") from exc
    doc = upgrade(doc)
    validate(doc)
    if doc.get("lead_id") != lead_id:
        raise DocError("corrupt", "the document names another lead")
    if canonical(doc) != text:
        # an older document this code upgrades: the database function must learn the upgrade too
        raise DocError("schema_unknown", "the document needs an upgrade the restore function lacks")
    return text


class _Pass:
    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn
        self.counts: Counter[str] = Counter()
        self.failed: Counter[str] = Counter()
        self.rows: Counter[str] = Counter()
        self.stopped: str | None = None

    def fail(self, lead_id: str, code: str) -> None:
        with transaction(self.conn, TIMEOUTS):
            self.conn.execute(_RESULT, [lead_id, "failed", code])
        self.failed[code] += 1

    def read_failed(self, rec: Record, code: str) -> None:
        """One more try for a read error: the record stays pending (its transcripts held) until the
        wait runs out; tries only order the queue."""
        with transaction(self.conn, TIMEOUTS):
            self.conn.execute(_RESULT, [rec.lead_id, "pending", code])
        self.counts["read_failed"] += 1
        if code == "read_too_large":
            self.counts["read_too_large"] += 1

    def restore(
        self, records: list[Record], reader: FetchReader, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """One archive read per mark day and at most 1000 leads, then each lead; reads stop when
        PASS_SECONDS have passed (the rest wait for the next pass)."""
        deadline = clock() + PASS_SECONDS
        by_day: dict[date, list[Record]] = {}
        for rec in records:  # the queue's order, kept inside each day
            by_day.setdefault(mark_day(rec.archived_at), []).append(rec)
        groups = [
            (day, [r for r in recs if r.lead_id in set(ids)])
            for day, recs in by_day.items()
            for ids in id_groups([r.lead_id for r in recs])
        ]
        for day, recs in groups:
            if clock() >= deadline:
                self.stopped = "out_of_time"
                return
            wanted = {r.lead_id: r.digest for r in recs}
            try:
                fetched = reader.fetch(wanted, day)
            except (TotalBytesCapExceeded, DayAccountUnavailable) as exc:
                self.stopped = "bq_day_spent" if isinstance(exc, TotalBytesCapExceeded) else "bq_day_unsaved"
                log.warning("restore: the archive allowance stops the pass (%s); the leads wait",
                            self.stopped)  # fmt: skip
                return
            except BytesCapExceeded:  # the day's partition is over the per-query cap: no split helps
                log.error("restore: an archive day partition is larger than HUB_BQ_ARCHIVE_QUERY_MAX_BYTES; "
                          "%d leads wait (read_too_large)", len(recs))  # fmt: skip
                for rec in recs:
                    self.read_failed(rec, "read_too_large")
                continue
            except Exception as exc:  # this day's leads count a try; the other days go on
                log.warning("restore: an archive read for %d leads failed (%s); they stay pending",
                            len(recs), type(exc).__name__)  # fmt: skip
                for rec in recs:
                    self.read_failed(rec, "read_error")
                continue
            for rec in recs:
                self.one(rec.lead_id, rec.digest, fetched.get(rec.lead_id))

    def one(self, lead_id: str, digest: str, row: Any) -> dict[str, Any] | None:
        if row is None:
            self.fail(lead_id, "archive_row_missing")
            log.error("restore: an archived lead's row is missing from the archive (archive_row_missing)")
            return None
        try:
            text = checked_doc(lead_id, digest, row)
        except DocError as exc:
            self.fail(lead_id, exc.code)
            return None
        try:
            with transaction(self.conn, TIMEOUTS):
                got = self.conn.execute(_RESTORE, [lead_id, text]).fetchone()[0]  # type: ignore[index]
        except psycopg.OperationalError:
            raise
        except psycopg.Error as exc:
            log.warning("restore: the database rejected a document (%s)", type(exc).__name__)
            self.fail(lead_id, "rejected")
            return None
        got = dict(got or {})
        if not got.get("restored"):
            code = str(got.get("error") or "rejected")
            if code in _NOT_OURS:
                self.counts["skipped_" + code] += 1
            else:
                self.fail(lead_id, code)
            return got
        self.counts["restored"] += 1
        if got.get("exact"):
            self.counts["exact"] += 1
        else:
            self.counts["partial"] += 1
            log.warning(
                "restore: a lead was restored partly (%d calls missing, %d events skipped, %d calls moved "
                "on); its record is kept as partial", int(got.get("calls_missing", 0) or 0),
                int(got.get("events_skipped", 0) or 0), int(got.get("calls_kept", 0) or 0),
            )  # fmt: skip
        for key in ("calls_missing", "calls_kept", "events_skipped", "marks_dropped"):
            self.counts[key] += int(got.get(key, 0) or 0)
        for key in ROW_KEYS:
            self.rows[key] += int(got.get(key, 0) or 0)
        return got

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            **dict(sorted(self.counts.items())),
            "failed": dict(sorted(self.failed.items())),
            "rows": dict(sorted(self.rows.items())),
        }
        if self.stopped:
            out["stopped"] = self.stopped
        return out


def restore_pending(
    conn: psycopg.Connection,
    reader: FetchReader | None,
    settings: RestoreSettings,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """One restore pass (module text). Returns its counts; raises only when the database cannot be
    reached (the caller logs it; the facts run before it has committed)."""
    with transaction(conn, TIMEOUTS):
        expired = int(conn.execute(_EXPIRE, [settings.wait_hours]).fetchone()[0] or 0)  # type: ignore[index]
        db_now = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
        kept = bookkeeping.get_state(conn, STATE_LANE, STATE_SOURCE).detail
    if expired:
        log.warning("restore: %d pending restores waited too long and failed (wait_expired); their "
                    "transcripts go on", expired)  # fmt: skip
    today = db_now.astimezone(IST).date().isoformat()
    done = int(kept.get("done", 0) or 0) if kept.get("day") == today else 0
    out: dict[str, Any] = {"mode": settings.mode, "wait_expired": expired}
    p = _Pass(conn)
    if settings.hold:
        out["skipped"] = "hold"
    elif reader is None:
        out["skipped"] = "not configured"
    elif done >= settings.day_max:
        out["skipped"] = "day_max"
    else:
        with transaction(conn, TIMEOUTS):
            asked = min(settings.batch, settings.day_max - done)
            records = [Record(r[0], r[1], r[2], int(r[3] or 0)) for r in conn.execute(_LIST, [asked])]
        out["asked"] = len(records)
        if records:
            p.restore(records, reader, clock)
    out.update(p.summary())
    restored = int(p.counts.get("restored", 0))
    with transaction(conn, TIMEOUTS):
        figures = dict(conn.execute(_COUNTS).fetchone()[0] or {})  # type: ignore[index]
        out["pending"] = int(figures.get("pending", 0) or 0)
        bookkeeping.put_state(conn, STATE_LANE, STATE_SOURCE, watermark=db_now,
                              detail={"day": today, "done": done + restored, "last": out,
                                      "at": db_now.isoformat()})  # fmt: skip
    if out.get("asked") or expired or out["failed"]:
        log.info(
            "restore: %d asked, %d restored (%d exact, %d partial), %d failed %s, %d read errors, %d calls "
            "missing; %d still pending%s",
            out.get("asked", 0), restored, p.counts.get("exact", 0), p.counts.get("partial", 0),
            sum(p.failed.values()), out["failed"] or "", p.counts.get("read_failed", 0),
            p.counts.get("calls_missing", 0), out["pending"],
            f" ({why})" if (why := out.get("skipped") or out.get("stopped")) else "",
        )  # fmt: skip
    elif out.get("skipped") and out["pending"]:
        log.warning("restore: %d restores pending, none read (%s)", out["pending"], out["skipped"])
    return out


def restore_one(conn: psycopg.Connection, reader: FetchReader, lead_id: str) -> dict[str, Any]:
    """The manual restore of one stored lead whose restore is pending or failed: {"result": ...}
    with `restored`, `partial` (a partial record: nothing done), `no_record` when it has none, or
    the refusal or failure code."""
    with transaction(conn, TIMEOUTS):
        row = conn.execute(_ONE, [lead_id]).fetchone()
    if row is None:
        return {"result": "no_record"}
    _lead, archived_at, digest, state = row
    if state == "partial":
        return {"result": "partial"}
    p = _Pass(conn)
    try:
        fetched = reader.fetch({lead_id: digest}, mark_day(archived_at))
    except Exception as exc:  # reported as a code; the record is left as it was
        return {"result": "read_error", "error": type(exc).__name__}
    got = p.one(lead_id, digest, fetched.get(lead_id))
    if got is not None and got.get("restored"):
        return {"result": "restored", **got}
    code = next(iter(p.failed), None) or (got or {}).get("error") or "rejected"
    return {"result": str(code)}


def drop_one(conn: psycopg.Connection, lead_id: str) -> dict[str, Any]:
    """The manual giving up (`python -m hub_worker --restore-drop <id>`) of a failed or partial
    restore of a stored lead: deletes its removal record and text-free exchanges
    (`worker.restore_drop`) and returns what was given up, counts only; {"dropped": false,
    "reason": ...} for any other record."""
    with transaction(conn, TIMEOUTS):
        got = conn.execute("select worker.restore_drop(%s)", [lead_id]).fetchone()[0]  # type: ignore[index]
    return dict(got or {})
