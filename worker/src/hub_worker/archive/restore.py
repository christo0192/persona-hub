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
3. At most HUB_RESTORE_BATCH pending records, oldest asked first, within HUB_RESTORE_DAY_MAX
   restores an IST day (counted in sync_state facts / restore), are fetched in ONE archive read
   (`archive.reader.fetch`: the latest row of each lead on the records' day partitions, on the day
   account's `archive` allowance).
   - The read fails (the allowance is used up or cannot be read, the warehouse does not answer):
     every lead of the batch stays pending with one more try counted (`restore_tries`).
   - Per lead: no row: failed `archive_row_missing` (an error: the proof found it before the
     removal). The row is checked before anything is written: its content digest is the record's
     (`digest_mismatch`), the SHA-256 of its `doc_json` is that digest (`corrupt`), the document
     parses, is brought to the current schema version (`schema_unknown` when this code cannot) and
     validates, and names the lead (`corrupt`). Then `worker.restore_lead_analysis`, in the lead's
     own transaction, puts every analysis row back atomically or writes nothing (its refusals,
     such as `conflict` when the lead already has analysis, fail the restore with that code; a
     row the database rejects fails it as `rejected`).
4. The counts (restored, exact, failed by reason, rows per table, calls missing) go to the facts
   run's log and to sync_state facts / restore. No lead id is logged or stored.

`restore_one` is the manual command (`python -m hub_worker --restore-lead <id>`): the same checks
and the same database function for one stored lead whose restore is pending or failed; it refuses
while the lead has any analysis (merging is out of scope).
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from typing import Any, Protocol

import psycopg

from hub_worker.archive.doc import DocError, canonical, parse_doc, upgrade, validate
from hub_worker.db import bookkeeping
from hub_worker.db.connection import Timeouts, transaction
from hub_worker.logs import get_logger
from hub_worker.retention.settings import RestoreSettings
from hub_worker.sources.bq_runner import DayAccountUnavailable, TotalBytesCapExceeded
from hub_worker.workdays import IST

log = get_logger(__name__)

STATE_LANE = "facts"
STATE_SOURCE = "restore"  # sync_state facts / restore: today's restores and the last pass's counts
TIMEOUTS = Timeouts(statement_ms=120_000, lock_ms=5_000, idle_in_transaction_ms=300_000)

_EXPIRE = "select worker.restore_expire(%s)"
_LIST = "select lead_id, archived_at, content_digest from worker.restore_pending_list(%s)"
_ONE = "select lead_id, archived_at, content_digest, restore_state from worker.restore_record(%s)"
_RESULT = "select worker.restore_result(%s, %s, %s)"
_RESTORE = "select worker.restore_lead_analysis(%s, %s::jsonb, %s)"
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

    def fetch(self, ids: Iterable[str], days: Iterable[date]) -> Mapping[str, Any]: ...


def mark_day(at: datetime) -> date:
    """The warehouse day partition of a load time (its UTC date)."""
    return at.astimezone(UTC).date()


def checked_doc(lead_id: str, record_digest: str, row: Any) -> str:
    """The canonical text of an archive row's document, after every check that needs no database:
    raises DocError(digest_mismatch | corrupt | schema_unknown)."""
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
    return canonical(doc)


class _Pass:
    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn
        self.counts: Counter[str] = Counter()
        self.failed: Counter[str] = Counter()
        self.rows: Counter[str] = Counter()

    def fail(self, lead_id: str, code: str) -> None:
        with transaction(self.conn, TIMEOUTS):
            self.conn.execute(_RESULT, [lead_id, "failed", code])
        self.failed[code] += 1

    def retry(self, lead_id: str, code: str) -> None:
        with transaction(self.conn, TIMEOUTS):
            self.conn.execute(_RESULT, [lead_id, "pending", code])

    def restore(self, records: list[tuple[str, datetime, str]], reader: FetchReader) -> None:
        """One archive read for `records` ((lead id, archived_at, content digest)), then each lead."""
        ids = [r[0] for r in records]
        try:
            fetched = reader.fetch(ids, {mark_day(r[1]) for r in records})
        except Exception as exc:  # any read failure: the leads stay pending, bounded by the wait
            code = (
                "bq_day_spent" if isinstance(exc, TotalBytesCapExceeded)
                else "bq_day_unsaved" if isinstance(exc, DayAccountUnavailable)
                else "read_error"
            )  # fmt: skip
            log.warning("restore: the archive read for %d leads failed (%s, %s); they stay pending",
                        len(ids), code, type(exc).__name__)  # fmt: skip
            for lead_id in ids:
                self.retry(lead_id, code)
            self.counts["read_failed"] += len(ids)
            return
        for lead_id, _at, digest in records:
            self.one(lead_id, digest, fetched.get(lead_id))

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
                got = self.conn.execute(_RESTORE, [lead_id, text, digest]).fetchone()[0]  # type: ignore[index]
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
        self.counts["exact" if got.get("exact") else "inexact"] += 1
        self.counts["calls_missing"] += int(got.get("calls_missing", 0) or 0)
        self.counts["marks_dropped"] += int(got.get("marks_dropped", 0) or 0)
        for key in ROW_KEYS:
            self.rows[key] += int(got.get(key, 0) or 0)
        return got

    def summary(self) -> dict[str, Any]:
        return {**dict(sorted(self.counts.items())), "failed": dict(sorted(self.failed.items())),
                "rows": dict(sorted(self.rows.items()))}  # fmt: skip


def restore_pending(
    conn: psycopg.Connection,
    reader: FetchReader | None,
    settings: RestoreSettings,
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
            records = [(r[0], r[1], r[2]) for r in conn.execute(_LIST, [asked])]
        out["asked"] = len(records)
        if records:
            p.restore(records, reader)
    out.update(p.summary())
    with transaction(conn, TIMEOUTS):
        figures = dict(conn.execute(_COUNTS).fetchone()[0] or {})  # type: ignore[index]
        out["pending"] = int(figures.get("pending", 0) or 0)
        restored = int(p.counts.get("restored", 0))
        bookkeeping.put_state(conn, STATE_LANE, STATE_SOURCE, watermark=db_now,
                              detail={"day": today, "done": done + restored, "last": out,
                                      "at": db_now.isoformat()})  # fmt: skip
    if out.get("asked") or expired or out["failed"]:
        log.info(
            "restore: %d asked, %d restored (%d exact), %d failed %s, %d reads failed, %d calls missing; %d "
            "still pending%s",
            out.get("asked", 0), restored, p.counts.get("exact", 0), sum(p.failed.values()),
            out["failed"] or "", p.counts.get("read_failed", 0), p.counts.get("calls_missing", 0),
            out["pending"], f" ({out['skipped']})" if out.get("skipped") else "",
        )  # fmt: skip
    elif out.get("skipped") and out["pending"]:
        log.warning("restore: %d restores pending, none read (%s)", out["pending"], out["skipped"])
    return out


def restore_one(conn: psycopg.Connection, reader: FetchReader, lead_id: str) -> dict[str, Any]:
    """The manual restore of one stored lead whose restore is pending or failed: {"result": ...}
    with `restored`, or `no_record` when it has none, or the refusal or failure code."""
    with transaction(conn, TIMEOUTS):
        row = conn.execute(_ONE, [lead_id]).fetchone()
    if row is None:
        return {"result": "no_record"}
    p = _Pass(conn)
    _lead, archived_at, digest, _state = row
    try:
        fetched = reader.fetch([lead_id], [mark_day(archived_at)])
    except Exception as exc:  # reported as a code; the record is left as it was
        return {"result": "read_error", "error": type(exc).__name__}
    got = p.one(lead_id, digest, fetched.get(lead_id))
    if got is not None and got.get("restored"):
        return {"result": "restored", **got}
    code = next(iter(p.failed), None) or (got or {}).get("error") or "rejected"
    return {"result": str(code)}
