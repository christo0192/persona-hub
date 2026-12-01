"""Watermarks (`private.sync_state`) and the run log (`private.sync_run`), design 4.2.

Watermarks only move forward and are written inside the same transaction as the data they
describe, so they advance only when that data commits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from hub_worker.logs import scrub

LANES = ("facts", "analysis", "housekeeping")
MAX_ERROR_CHARS = 1000


@dataclass(frozen=True)
class SyncState:
    lane: str
    source: str
    watermark: datetime | None
    detail: dict[str, Any] = field(default_factory=dict)


def get_state(conn: psycopg.Connection, lane: str, source: str) -> SyncState:
    row = conn.execute(
        "select watermark, detail from worker.sync_state where lane = %s and source = %s",
        [lane, source],
    ).fetchone()
    if row is None:
        return SyncState(lane, source, None, {})
    return SyncState(lane, source, row[0], dict(row[1] or {}))


def put_state(
    conn: psycopg.Connection,
    lane: str,
    source: str,
    *,
    watermark: datetime | None,
    detail: dict[str, Any],
) -> bool:
    """Write a watermark and detail. The watermark never moves backwards: a smaller or null value
    keeps the stored one. Returns True when the row changed."""
    row = conn.execute(
        """insert into worker.sync_state as s (lane, source, watermark, detail, updated_at)
           values (%s, %s, %s, %s, pg_catalog.now())
           on conflict (lane, source) do update
             set watermark = greatest(s.watermark, excluded.watermark),
                 detail = excluded.detail,
                 updated_at = excluded.updated_at
             where s.watermark is distinct from greatest(s.watermark, excluded.watermark)
                or s.detail is distinct from excluded.detail
           returning 1""",
        [lane, source, watermark, Jsonb(detail)],
    ).fetchone()
    return row is not None


def start_run(conn: psycopg.Connection, lane: str) -> int:
    if lane not in LANES:
        raise ValueError(f"unknown lane {lane!r}")
    row = conn.execute(
        "insert into worker.sync_run (lane, status, rows)"
        " values (%s, 'running', '{}'::jsonb) returning run_id",
        [lane],
    ).fetchone()
    assert row is not None
    return int(row[0])


def finish_run(
    conn: psycopg.Connection,
    run_id: int,
    *,
    ok: bool,
    rows: dict[str, Any],
    error: str | None = None,
) -> None:
    conn.execute(
        """update worker.sync_run
              set status = %s, finished_at = pg_catalog.now(), rows = %s, error = %s
            where run_id = %s and status = 'running'""",
        ["ok" if ok else "failed", Jsonb(rows), None if ok else safe_error(error), run_id],
    )


def close_interrupted_runs(conn: psycopg.Connection, lane: str) -> int:
    """Mark runs left 'running' by a process that died as failed. Call once at start-up, while
    holding the single-instance lock, so no live run is touched."""
    cur = conn.execute(
        """update worker.sync_run
              set status = 'failed', finished_at = pg_catalog.now(), error = 'interrupted: process ended'
            where lane = %s and status = 'running'""",
        [lane],
    )
    return cur.rowcount


def safe_error(error: str | None) -> str | None:
    """An error text fit for the run log: scrubbed of anything that looks like an id or contact
    detail, and cut short."""
    if error is None:
        return None
    return scrub(error)[:MAX_ERROR_CHARS]


def describe_exception(exc: BaseException) -> str:
    first_line = str(exc).splitlines()[0] if str(exc) else ""
    sqlstate = getattr(exc, "sqlstate", None)
    prefix = f"{type(exc).__name__}" + (f" [{sqlstate}]" if sqlstate else "")
    return safe_error(f"{prefix}: {first_line}") or prefix
