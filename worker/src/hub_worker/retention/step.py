"""The nightly housekeeping step `retire_leads`: delete quiet leads that were never analysed, then
the quiet analysed leads whose analysis the warehouse archive provably holds, then the India ids
that have no lead row.

It runs in the nightly housekeeping process, which holds the single-instance lock, so no facts
run, calls refresh, poll or job runs beside it. With HUB_RETENTION_MODE (leads without analysis):
- off: nothing is read or written for them.
- dry_run: the candidates are listed (`worker.retention_candidates`) and counted with
  `worker.retention_preview` (bytes per table, every lead by keep reason, orphan India ids);
  nothing is deleted.
- on: the candidates (at most HUB_RETENTION_NIGHT_MAX, oldest entry date first) are deleted in
  batches of HUB_RETENTION_BATCH, one transaction each (`worker.retire_leads`: the retention lock,
  the hold flag, skip-locked rows and the rule checked again), until the list or the time budget
  (HUB_RETENTION_MINUTES) runs out. A batch that times out or waits too long for a lock is logged
  and counted, and the next batch runs. The hold flag (`private.app_flag` retention_hold) stops the
  step at the next batch. Each deleted lead leaves a removal record (`private.lead_retired`), so
  the facts sync stores it again only with its whole call history.

With HUB_RETENTION_ANALYSED_MODE (leads WITH analysis), after those, in the same time budget and
under the same hold flag, at most HUB_RETENTION_NIGHT_MAX_ANALYSED a night:
- off: nothing.
- dry_run / on: the candidates (`worker.retention_candidates(true, ...)`) in batches of
  HUB_RETENTION_BATCH, at most ANALYSED_BATCH_MAX (100) a batch. A batch whose delete times out, or
  meets a deadlock or a serialization failure, is logged and counted, and the next batch runs. For
  each batch the database says which leads have an archive mark that is their current document
  (`worker.retire_check`: the mark's database digest equals the digest of the document now); only
  those are asked about. The proof query (`archive.reader`, read only, on the day account's
  `archive` allowance, leaving half of it for the day's restores) lists the warehouse rows of those
  leads, one query per mark day and at most 1000 leads, the time budget checked between queries (a
  query refused for size is not split, since its estimate covers the whole day partition: that day's
  leads are `unproven`, counted `too_large`, and the per-query cap is too low for that day); a lead
  is PROVEN when a row was written with the mark's content digest and the bytes it holds now hash to
  that same digest. A lead with a mark that is not its current document is `changed` (the next
  night's mirror sends it again); one without a mark, or not proven, is `unproven`. dry_run counts
  and deletes nothing (it runs the proof query when the archive is configured and says so when it is
  not). on hands the proven leads with their digests to `worker.retire_analysed`, which locks the
  leads and every row their documents are built from, then checks the rule, every keep reason, the
  proof against the mark and the mark against the document again, in that one call, and only then
  removes a lead (with a removal record its restore needs). When the archive's day allowance (or the
  half left for restores) is used up or cannot be read, the analysed part stops for the night
  (`analysed.stopped`); any other proof read error is caught per day, its leads counted unproven
  (`proof_errors` by error class), and the rest goes on. With `on`, before anything, the archive
  table must report no table or partition expiration (`archive_check`): otherwise nothing analysed
  is deleted that night (`stopped: archive_expiring`, one error line). Nothing unproven is ever
  deleted.
Then, with HUB_RETENTION_MODE on, `worker.prune_india_ids`, whether or not the analysed part ran
or failed.

The counts go to the night's sync_run row (the step's return value) and to sync_state
(housekeeping, retention), with the restore counts and the mirror lag (`worker.retired_counts`).
Any other error in a batch stops the step: the counts of the batches already committed are logged
and written to sync_state first, then the error fails the step. No lead id is ever logged or
stored.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol

import psycopg
from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb

from hub_worker.archive.reader import id_groups
from hub_worker.db import bookkeeping
from hub_worker.db.connection import Timeouts, transaction
from hub_worker.logs import get_logger
from hub_worker.retention.settings import RetentionSettings
from hub_worker.sources.bq_runner import (
    BytesCapExceeded,
    DayAccountUnavailable,
    PollReserveRefusal,
    TotalBytesCapExceeded,
)

log = get_logger(__name__)

LANE = "housekeeping"
STATE_SOURCE = "retention"  # sync_state housekeeping / retention: the last night's counts
# the candidate list and the dry run's counts scan every lead once; a batch's statement time limit
# is the 120 s set here (retire_leads only shortens its own lock waits to 5 s)
SCAN_TIMEOUTS = Timeouts(statement_ms=120_000, lock_ms=5_000, idle_in_transaction_ms=300_000)
BATCH_TIMEOUTS = Timeouts(statement_ms=120_000, lock_ms=5_000, idle_in_transaction_ms=300_000)
# analysed leads in one delete call: the busy check of the child rows slows with their number
ANALYSED_BATCH_MAX = 100

_CANDIDATES = "select lead_id from worker.retention_candidates(false, %s, %s)"
_ANALYSED_CANDIDATES = "select lead_id from worker.retention_candidates(true, %s, %s)"
_PREVIEW = "select worker.retention_preview(%s, %s)"
_RETIRE = "select worker.retire_leads(%s, %s)"
_CHECK = "select lead_id, archived_at, content_digest, current from worker.retire_check(%s)"
_RETIRE_ANALYSED = "select worker.retire_analysed(%s, %s, %s)"
_PRUNE_INDIA = "select worker.prune_india_ids()"
_COUNTS = "select worker.retired_counts(true)"

# what a batch's answer counts, summed over the night
_BATCH_KEYS = (
    "asked",
    "missing",
    "locked_elsewhere",
    "kept",
    "refused_analysed",
    "retired",
    "india_ids_deleted",
)
# what an analysed batch's delete answers (`worker.retire_analysed`), summed over the night; the
# names say they were decided at the delete, after the worker's own check and proof
_ANALYSED_DELETE_KEYS = {
    "missing": "missing",
    "locked_elsewhere": "locked_elsewhere",
    "kept": "kept_at_delete",
    "refused_unanalysed": "refused_unanalysed",
    "unproven": "unproven_at_delete",
    "changed": "changed_at_delete",
    "retired": "retired",
    "india_ids_deleted": "india_ids_deleted",
}


class ProofReader(Protocol):
    """The warehouse proof query (hub_worker.archive.reader.ArchiveReader.proofs)."""

    def proofs(self, ids: Any, day: Any) -> dict[str, list[Any]]: ...


def run_retention(
    connect: Callable[[], psycopg.Connection],
    settings: RetentionSettings,
    *,
    reader: ProofReader | None = None,
    archive_check: Callable[[], str | None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """The step. Returns its counts (for sync_run); raises when the database cannot be read or a
    batch fails other than by a timeout (the step then shows as failed in the night's run).
    `reader`: the archive's proof query, None when the archive is not configured (no analysed lead
    is then proven). `archive_check`: says why the archive table cannot be trusted to keep its rows
    (a table or partition expiration), None when it can; without it (the archive's writer is not
    configured) analysed leads are not deleted."""
    if not settings.counting and not settings.analysed_counting:
        log.info("retention: off; nothing read or deleted")
        return {"mode": "off"}
    opts = Jsonb(settings.opts())
    with connect() as conn:
        deadline = clock() + settings.minutes * 60
        if settings.counting:
            with transaction(conn, SCAN_TIMEOUTS):
                ids = [r[0] for r in conn.execute(_CANDIDATES, [settings.night_max, opts]).fetchall()]
            out = (
                _dry_run(conn, ids, opts)
                if settings.dry_run
                else _retire(conn, ids, opts, settings, clock, deadline)
            )
        else:
            out = {"mode": "off"}
        try:
            if settings.analysed_counting:
                analysed = _Analysed(conn, opts, settings, reader, clock, deadline, out)
                out["analysed"] = analysed.run(archive_check)
        finally:
            # the India ids and the stored leads' records, whether the analysed part ran or failed
            if settings.on:
                _prune(conn, out)
        _figures(conn, out)
        _record(conn, out)
    return out


def _record(conn: psycopg.Connection, out: dict[str, Any]) -> None:
    """The night's counts into sync_state (housekeeping, retention): the Ops page lists the row."""
    with transaction(conn):
        now = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
        bookkeeping.put_state(conn, LANE, STATE_SOURCE, watermark=now, detail={**out, "at": now.isoformat()})


def _figures(conn: psycopg.Connection, out: dict[str, Any]) -> None:
    """The restore counts and the mirror lag beside the night's counts (analysed mode only; a
    database without the function, or a failure, leaves them out and the step goes on)."""
    if "analysed" not in out:
        return
    try:
        with transaction(conn, SCAN_TIMEOUTS):
            out["records"] = dict(conn.execute(_COUNTS).fetchone()[0] or {})  # type: ignore[index]
    except psycopg.Error as exc:
        log.warning("retention: the record counts could not be read (%s)", type(exc).__name__)


def _fail(conn: psycopg.Connection, partial: dict[str, Any], exc: BaseException) -> None:
    log.error(
        "retention: stopped by %s after %d leads deleted; the counts so far are recorded",
        type(exc).__name__, int(partial.get("retired", 0) or 0)
        + int((partial.get("analysed") or {}).get("retired", 0) or 0),
    )  # fmt: skip
    try:
        _record(conn, {**partial, "failed": type(exc).__name__})
    except Exception as record_exc:  # the connection may be gone; the log line above stays
        log.warning("retention: the counts could not be recorded (%s)", type(record_exc).__name__)


def _dry_run(conn: psycopg.Connection, ids: list[str], opts: Jsonb) -> dict[str, Any]:
    with transaction(conn, SCAN_TIMEOUTS):
        preview = conn.execute(_PREVIEW, [ids, opts]).fetchone()[0]  # type: ignore[index]
    preview = dict(preview or {})
    candidates = dict(preview.get("candidates") or {})
    out: dict[str, Any] = {
        "mode": "dry_run",
        "candidates": len(ids),
        "candidates_unanalysed": int(candidates.get("unanalysed", 0) or 0),
        "candidates_analysed": int(candidates.get("analysed", 0) or 0),
        "leads": int(preview.get("leads", 0) or 0),
        "kept": {k: int(v) for k, v in sorted(dict(preview.get("kept") or {}).items())},
        "bytes": {k: int(v) for k, v in sorted(dict(preview.get("bytes") or {}).items())},
        "orphan_india_ids": int(preview.get("orphan_india_ids", 0) or 0),
        "retired_records": int(preview.get("retired_records", 0) or 0),
        "held": bool(preview.get("held")),
    }
    log.info(
        "retention dry run: %d leads, %d would be deleted tonight (%d removable unanalysed, %d removable "
        "analysed), about %.1f MB of row data, %d India ids with no lead",
        out["leads"], out["candidates"], out["candidates_unanalysed"], out["candidates_analysed"],
        sum(out["bytes"].values()) / 1e6, out["orphan_india_ids"],
    )  # fmt: skip
    return out


def _retire(
    conn: psycopg.Connection,
    ids: list[str],
    opts: Jsonb,
    settings: RetentionSettings,
    clock: Callable[[], float],
    deadline: float,
) -> dict[str, Any]:
    totals: Counter[str] = Counter()
    state = {"held": False, "out_of_time": False, "batches": 0, "timed_out": 0}

    def summary() -> dict[str, Any]:
        return {
            "mode": "on",
            "candidates": len(ids),
            "batches": state["batches"],
            "batches_timed_out": state["timed_out"],
            "out_of_time": state["out_of_time"],
            "held": state["held"],
            **{k: totals.get(k, 0) for k in _BATCH_KEYS},
        }

    try:
        for start in range(0, len(ids), settings.batch):
            if clock() >= deadline:
                state["out_of_time"] = True
                break
            chunk = ids[start : start + settings.batch]
            try:
                with transaction(conn, BATCH_TIMEOUTS):
                    got = conn.execute(_RETIRE, [chunk, opts]).fetchone()[0]  # type: ignore[index]
            except (pg_errors.QueryCanceled, pg_errors.LockNotAvailable) as exc:
                state["timed_out"] += 1
                log.warning("retention: a batch of %d leads gave up (%s); the next batch runs", len(chunk),
                            type(exc).__name__)  # fmt: skip
                continue
            got = dict(got or {})
            if got.get("held"):
                state["held"] = True
                break
            state["batches"] += 1
            totals.update({k: int(got.get(k, 0) or 0) for k in _BATCH_KEYS})
    except Exception as exc:
        # the batches before this one are committed: keep their counts, then fail the step
        _fail(conn, summary(), exc)
        raise
    out = summary()
    if out["held"]:
        log.warning("retention: the hold flag is set; deletes stopped")
    log.info(
        "retention: %d candidates, %d leads deleted in %d batches (%d kept on the re-check, %d analysed "
        "refused, %d held by another transaction, %d batches gave up%s); %d India ids deleted with them",
        out["candidates"], out["retired"], out["batches"], out["kept"], out["refused_analysed"],
        out["locked_elsewhere"], out["batches_timed_out"],
        ", time budget used up" if out["out_of_time"] else "", out["india_ids_deleted"],
    )  # fmt: skip
    return out


def _prune(conn: psycopg.Connection, out: dict[str, Any]) -> None:
    """`worker.prune_india_ids`, unless the hold flag stopped the night."""
    held = out.get("held") or (out.get("analysed") or {}).get("held")
    pruned: dict[str, Any] = {}
    if held:
        out["held"] = True
    else:
        try:
            with transaction(conn, BATCH_TIMEOUTS):
                pruned = dict(conn.execute(_PRUNE_INDIA).fetchone()[0] or {})  # type: ignore[index]
        except Exception as exc:
            _fail(conn, out, exc)
            raise
        out["held"] = bool(pruned.get("held"))
    out["orphan_india_ids_deleted"] = int(pruned.get("deleted", 0) or 0)
    out["retired_erased"] = int(pruned.get("retired_erased", 0) or 0)
    out["retired_stored"] = int(pruned.get("retired_stored", 0) or 0)
    out["restore_marked"] = int(pruned.get("restore_marked", 0) or 0)
    log.info(
        "retention: %d India ids without a lead deleted; removal records dropped: %d of erased leads, %d "
        "of leads stored again; %d restores asked for", out["orphan_india_ids_deleted"],
        out["retired_erased"], out["retired_stored"], out["restore_marked"],
    )  # fmt: skip


def mark_day(at: datetime) -> Any:
    """The warehouse day partition of a mark: the UTC date of its load time."""
    return at.astimezone(UTC).date()


class _Analysed:
    """The analysed part of one night (module text)."""

    def __init__(
        self,
        conn: psycopg.Connection,
        opts: Jsonb,
        settings: RetentionSettings,
        reader: ProofReader | None,
        clock: Callable[[], float],
        deadline: float,
        night: dict[str, Any],
    ) -> None:
        self.conn = conn
        self.opts = opts
        self.settings = settings
        self.reader = reader
        self.clock = clock
        self.deadline = deadline
        self.night = night
        self.counts: Counter[str] = Counter()
        self.proof_errors: Counter[str] = Counter()
        self.state: dict[str, Any] = {"held": False, "out_of_time": False, "stopped": None}
        self.candidates = 0

    def summary(self) -> dict[str, Any]:
        keys = ("checked", "changed", "unmarked", "unproven", "too_large", "proven", "batches",
                "batches_timed_out", "batches_changed", *_ANALYSED_DELETE_KEYS.values())  # fmt: skip
        out: dict[str, Any] = {
            "mode": self.settings.analysed_mode,
            "candidates": self.candidates,
            "proof": "configured" if self.reader is not None else "not configured",
            **{k: self.counts.get(k, 0) for k in dict.fromkeys(keys)},
            **self.state,
        }
        if self.proof_errors:
            out["proof_errors"] = dict(sorted(self.proof_errors.items()))
        return out

    def run(self, archive_check: Callable[[], str | None] | None = None) -> dict[str, Any]:
        try:
            if self.settings.analysed_on and not self._archive_kept(archive_check):
                return self.summary()
            self._run()
        except Exception as exc:
            _fail(self.conn, {**self.night, "analysed": self.summary()}, exc)
            raise
        out = self.summary()
        if self.reader is None:
            log.warning("retention (analysed): the archive is not configured; no analysed lead is proven")
        log.info(
            "retention (analysed, %s): %d candidates, %d checked: %d proven, %d changed since their mark, %d "
            "without a mark, %d not proven; %d deleted%s%s",
            out["mode"], out["candidates"], out["checked"], out["proven"], out["changed"], out["unmarked"],
            out["unproven"], out["retired"], ", time budget used up" if out["out_of_time"] else "",
            f", stopped ({out['stopped']})" if out["stopped"] else "",
        )  # fmt: skip
        return out

    def _archive_kept(self, archive_check: Callable[[], str | None] | None) -> bool:
        """With `on`: the archive table keeps every row (no table or partition expiration), or no
        analysed lead is deleted tonight."""
        if archive_check is None:
            problem = "the archive table cannot be checked (no archive writer configured)"
        else:
            try:
                problem = archive_check()
            except Exception as exc:  # the table could not be read: not trusted tonight
                problem = f"the archive table could not be read ({type(exc).__name__})"
        if problem is None:
            return True
        self.state["stopped"] = "archive_expiring" if "expir" in problem else "archive_unchecked"
        log.error("retention (analysed): no analysed lead is removed tonight: %s", problem)
        return False

    def _run(self) -> None:
        s = self.settings
        if s.analysed_on and self.night.get("held"):  # the deletes met the hold flag: none more tonight
            self.state["held"] = True
            return
        with transaction(self.conn, SCAN_TIMEOUTS):
            ids = [r[0] for r in self.conn.execute(_ANALYSED_CANDIDATES, [s.night_max_analysed, self.opts])]
        self.candidates = len(ids)
        size = min(s.batch, ANALYSED_BATCH_MAX)
        for start in range(0, len(ids), size):
            if self.clock() >= self.deadline:
                self.state["out_of_time"] = True
                break
            if not self._batch(ids[start : start + size]):
                break

    def _batch(self, chunk: list[str]) -> bool:
        """One batch; False stops the analysed part for the night."""
        with transaction(self.conn, SCAN_TIMEOUTS):
            checked = self.conn.execute(_CHECK, [chunk]).fetchall()
        self.counts["checked"] += len(checked)
        current: dict[str, tuple[datetime, str]] = {}
        for lead_id, archived_at, digest, is_current in checked:
            if archived_at is None:
                self.counts["unmarked"] += 1
            elif not is_current:
                self.counts["changed"] += 1
            else:
                current[lead_id] = (archived_at, digest)
        if not current:
            return True
        if self.reader is None:
            self.counts["unproven"] += len(current)
            return True
        reader = self.reader
        by_day: dict[Any, list[str]] = {}
        for lead_id, (at, _digest) in current.items():
            by_day.setdefault(mark_day(at), []).append(lead_id)
        proofs: dict[str, list[Any]] = {}
        answered: set[str] = set()
        go_on = True
        groups = [(day, part) for day, ids in sorted(by_day.items()) for part in id_groups(ids)]
        for day, ids in groups:
            if go_on and self.clock() >= self.deadline:  # the time budget, between queries
                self.state["out_of_time"], go_on = True, False
            if not go_on:
                self.counts["unproven"] += len(ids)
                continue
            try:
                got = reader.proofs(ids, day)
            except BytesCapExceeded:  # the day's partition is over the per-query cap: no split helps
                self.counts["too_large"] += len(ids)
                self.counts["unproven"] += len(ids)
                log.error("retention (analysed): an archive day partition is larger than "
                          "HUB_BQ_ARCHIVE_QUERY_MAX_BYTES; %d leads not proven (too_large)",
                          len(ids))  # fmt: skip
                continue
            except PollReserveRefusal:  # half of the day's allowance is kept for the restores
                self.state["stopped"], go_on = "restore_reserve", False
                self.counts["unproven"] += len(ids)
                continue
            except TotalBytesCapExceeded:
                self.state["stopped"], go_on = "bq_day_spent", False
                self.counts["unproven"] += len(ids)
                continue
            except DayAccountUnavailable:
                self.state["stopped"], go_on = "bq_day_unsaved", False
                self.counts["unproven"] += len(ids)
                continue
            except Exception as exc:  # this day's leads are not proven tonight; the rest goes on
                self.proof_errors[type(exc).__name__] += len(ids)
                self.counts["unproven"] += len(ids)
                log.warning("retention (analysed): a proof read of %d leads failed (%s); they stay",
                            len(ids), type(exc).__name__)  # fmt: skip
                continue
            answered.update(ids)
            proofs.update(got)
        proven: dict[str, str] = {}
        for lead_id, (_at, digest) in current.items():
            if lead_id not in answered:  # counted above: its read was refused, failed or not made
                continue
            rows = proofs.get(lead_id, [])
            if any(p.content_digest == digest and p.stored_digest == digest for p in rows):
                proven[lead_id] = digest
            else:
                self.counts["unproven"] += 1
        self.counts["proven"] += len(proven)
        if self.settings.analysed_on and proven and not self._delete(proven):
            return False
        return go_on

    def _delete(self, proven: dict[str, str]) -> bool:
        proofs = Jsonb([{"lead_id": lead_id, "digest": digest} for lead_id, digest in sorted(proven.items())])
        try:
            with transaction(self.conn, BATCH_TIMEOUTS):
                got = self.conn.execute(_RETIRE_ANALYSED, [sorted(proven), proofs, self.opts]).fetchone()[0]  # type: ignore[index]
        except (pg_errors.QueryCanceled, pg_errors.LockNotAvailable) as exc:
            self.counts["batches_timed_out"] += 1
            log.warning("retention (analysed): a batch of %d leads gave up (%s); the next batch runs",
                        len(proven), type(exc).__name__)  # fmt: skip
            return True
        except (pg_errors.SerializationFailure, pg_errors.DeadlockDetected) as exc:
            # a document changed between its check and its delete, or a writer and the delete waited on
            # each other: nothing of the batch was kept
            self.counts["batches_changed"] += 1
            log.warning("retention (analysed): a batch of %d leads was given up during its delete (%s); "
                        "nothing of it was removed", len(proven), type(exc).__name__)  # fmt: skip
            return True
        got = dict(got or {})
        if got.get("held"):
            self.state["held"] = True
            log.warning("retention: the hold flag is set; deletes stopped")
            return False
        self.counts["batches"] += 1
        for key, name in _ANALYSED_DELETE_KEYS.items():
            self.counts[name] += int(got.get(key, 0) or 0)
        return True
