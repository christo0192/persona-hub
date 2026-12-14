"""The nightly housekeeping step `retire_leads`: delete quiet leads that were never analysed, then
the India ids that have no lead row.

It runs in the nightly housekeeping process, which holds the single-instance lock, so no facts
run, calls refresh, poll or job runs beside it. With HUB_RETENTION_MODE:
- off: nothing is read or written; the step says so.
- dry_run: the candidates are listed (`worker.retention_candidates`) and counted with
  `worker.retention_preview` (bytes per table, every lead by keep reason, orphan India ids);
  nothing is deleted.
- on: the candidates (at most HUB_RETENTION_NIGHT_MAX, oldest entry date first) are deleted in
  batches of HUB_RETENTION_BATCH, one transaction each (`worker.retire_leads`: the retention lock,
  the hold flag, skip-locked rows and the rule checked again), until the list or the time budget
  (HUB_RETENTION_MINUTES) runs out. A batch that times out or waits too long for a lock is logged
  and counted, and the next batch runs. The hold flag (`private.app_flag` retention_hold) stops the
  step at the next batch. Then `worker.prune_india_ids`. Each deleted lead leaves a removal record
  (`private.lead_retired`), so the facts sync stores it again only with its whole call history.

The counts go to the night's sync_run row (the step's return value) and to sync_state
(housekeeping, retention). Any other error in a batch stops the step: the counts of the batches
already committed are logged and written to sync_state first, then the error fails the step. No
lead id is ever logged or stored.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from typing import Any

import psycopg
from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb

from hub_worker.db import bookkeeping
from hub_worker.db.connection import Timeouts, transaction
from hub_worker.logs import get_logger
from hub_worker.retention.settings import RetentionSettings

log = get_logger(__name__)

LANE = "housekeeping"
STATE_SOURCE = "retention"  # sync_state housekeeping / retention: the last night's counts
# the candidate list and the dry run's counts scan every lead once; a batch's statement time limit
# is the 120 s set here (retire_leads only shortens its own lock waits to 5 s)
SCAN_TIMEOUTS = Timeouts(statement_ms=120_000, lock_ms=5_000, idle_in_transaction_ms=300_000)
BATCH_TIMEOUTS = Timeouts(statement_ms=120_000, lock_ms=5_000, idle_in_transaction_ms=300_000)

_CANDIDATES = "select lead_id from worker.retention_candidates(false, %s, %s)"
_PREVIEW = "select worker.retention_preview(%s, %s)"
_RETIRE = "select worker.retire_leads(%s, %s)"
_PRUNE_INDIA = "select worker.prune_india_ids()"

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


def run_retention(
    connect: Callable[[], psycopg.Connection],
    settings: RetentionSettings,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """The step. Returns its counts (for sync_run); raises when the database cannot be read or a
    batch fails other than by a timeout (the step then shows as failed in the night's run)."""
    if not settings.counting:
        log.info("retention: off; nothing read or deleted")
        return {"mode": "off"}
    opts = Jsonb(settings.opts())
    with connect() as conn:
        with transaction(conn, SCAN_TIMEOUTS):
            ids = [r[0] for r in conn.execute(_CANDIDATES, [settings.night_max, opts]).fetchall()]
        out = _dry_run(conn, ids, opts) if settings.dry_run else _retire(conn, ids, opts, settings, clock)
        _record(conn, out)
    return out


def _record(conn: psycopg.Connection, out: dict[str, Any]) -> None:
    """The night's counts into sync_state (housekeeping, retention): the Ops page lists the row."""
    with transaction(conn):
        now = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
        bookkeeping.put_state(conn, LANE, STATE_SOURCE, watermark=now, detail={**out, "at": now.isoformat()})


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
        "analysed kept by this build), about %.1f MB of row data, %d India ids with no lead",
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
) -> dict[str, Any]:
    deadline = clock() + settings.minutes * 60
    totals: Counter[str] = Counter()
    state = {"held": False, "out_of_time": False, "batches": 0, "timed_out": 0}
    pruned: dict[str, Any] = {}

    def summary() -> dict[str, Any]:
        return {
            "mode": "on",
            "candidates": len(ids),
            "batches": state["batches"],
            "batches_timed_out": state["timed_out"],
            "out_of_time": state["out_of_time"],
            "held": state["held"],
            **{k: totals.get(k, 0) for k in _BATCH_KEYS},
            "orphan_india_ids_deleted": int(pruned.get("deleted", 0) or 0),
            "retired_erased": int(pruned.get("retired_erased", 0) or 0),
            "retired_stored": int(pruned.get("retired_stored", 0) or 0),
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
        if not state["held"]:
            with transaction(conn, BATCH_TIMEOUTS):
                pruned = dict(conn.execute(_PRUNE_INDIA).fetchone()[0] or {})  # type: ignore[index]
            state["held"] = bool(pruned.get("held"))
    except Exception as exc:
        # the batches before this one are committed: keep their counts, then fail the step
        partial = {**summary(), "failed": type(exc).__name__}
        log.error(
            "retention: stopped by %s after %d leads deleted in %d batches; the counts so far are "
            "recorded", type(exc).__name__, partial["retired"], partial["batches"],
        )  # fmt: skip
        try:
            _record(conn, partial)
        except Exception as record_exc:  # the connection may be gone; the log line above stays
            log.warning("retention: the counts could not be recorded (%s)", type(record_exc).__name__)
        raise
    out = summary()
    if out["held"]:
        log.warning("retention: the hold flag is set; deletes stopped")
    log.info(
        "retention: %d candidates, %d leads deleted in %d batches (%d kept on the re-check, %d analysed "
        "refused, %d held by another transaction, %d batches gave up%s); %d India ids deleted with them, "
        "%d without a lead; removal records dropped: %d of erased leads, %d of leads stored again",
        out["candidates"], out["retired"], out["batches"], out["kept"], out["refused_analysed"],
        out["locked_elsewhere"], out["batches_timed_out"],
        ", time budget used up" if out["out_of_time"] else "", out["india_ids_deleted"],
        out["orphan_india_ids_deleted"], out["retired_erased"], out["retired_stored"],
    )  # fmt: skip
    return out
