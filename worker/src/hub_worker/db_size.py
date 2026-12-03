"""The database-size watch. The hosted free plan turns the project read-only when the database
passes its size limit, and every read of this app writes an access-log row and a rate counter, so
read-only means the app stops. The worker therefore measures the database at the end of every
facts run (the scheduled sync and each batch of the facts backfill, the two writers that make it
grow quickly) and keeps the result where the Ops page and `/healthz` can read it.

- Measured: `pg_database_size(current_database())` and the five largest tables (with their
  indexes and TOAST, any schema but the catalogs), in the facts run's own transaction under a
  savepoint, so a failed measurement never fails the run. The worker role needs no function of
  its own for this: both are plain catalog functions.
- Stored: `sync_state` (lane `facts`, source `db_size`): the size, the limit and thresholds it
  was judged against, the share of the limit, the level and the five largest tables; the run's
  `sync_run` row carries the same under `db_size`, so the cause is in the run record.
- Judged: `high` at or over `HUB_DB_SIZE_WARN_PCT` (70) and `critical` at or over
  `HUB_DB_SIZE_CRIT_PCT` (85) of `HUB_DB_SIZE_LIMIT_MB` (500). `/healthz` warns `db_size_high` or
  `db_size_critical` (200, never a 503: a restart cannot shrink a database). A limit of 0
  switches the watch off: nothing is measured and nothing warns.

A megabyte here is 1,048,576 bytes, as Postgres's `pg_size_pretty` prints it. Deleting rows does
not make this number smaller by itself: Postgres reuses the space for new rows, and the files
shrink only after `VACUUM FULL` of the table (docs/runbooks/alerts.md, "Database size").
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg

from hub_worker.config import ConfigError, _int
from hub_worker.db import bookkeeping
from hub_worker.logs import get_logger

log = get_logger(__name__)

LANE = "facts"
SOURCE = "db_size"
MB = 1024 * 1024
LEVELS = ("ok", "high", "critical")

_SIZE_SQL = "select pg_catalog.pg_database_size(pg_catalog.current_database())"
# ordinary tables and materialised views of every schema but the catalogs; TOAST and indexes are
# counted with their table by pg_total_relation_size
_LARGEST_SQL = """
select n.nspname || '.' || c.relname, pg_catalog.pg_total_relation_size(c.oid)
  from pg_catalog.pg_class c
  join pg_catalog.pg_namespace n on n.oid = c.relnamespace
 where c.relkind in ('r', 'm')
   and n.nspname not in ('pg_catalog', 'information_schema')
   and n.nspname !~ '^pg_(toast|temp)'
 order by 2 desc, 1
 limit 5
"""


@dataclass(frozen=True)
class DbSizeSettings:
    limit_mb: int = 500
    warn_pct: int = 70
    crit_pct: int = 85

    def __post_init__(self) -> None:
        if self.limit_mb < 0:
            raise ValueError("the size limit cannot be negative")
        if not 1 <= self.warn_pct <= self.crit_pct <= 100:
            raise ValueError("the thresholds must be 1 <= warn <= critical <= 100 (per cent)")

    @property
    def on(self) -> bool:
        return self.limit_mb > 0


def load_db_size_settings(env: Mapping[str, str] | None = None) -> DbSizeSettings:
    env = os.environ if env is None else env
    limit = _int(env, "HUB_DB_SIZE_LIMIT_MB", 500, 0, 10_000_000)
    warn = _int(env, "HUB_DB_SIZE_WARN_PCT", 70, 1, 100)
    crit = _int(env, "HUB_DB_SIZE_CRIT_PCT", 85, 1, 100)
    if warn > crit:
        raise ConfigError(f"HUB_DB_SIZE_WARN_PCT ({warn}) may not be above HUB_DB_SIZE_CRIT_PCT ({crit})")
    return DbSizeSettings(limit_mb=limit, warn_pct=warn, crit_pct=crit)


def size_pct(size_bytes: int | None, settings: DbSizeSettings) -> float | None:
    """The size as a share of the limit, in per cent; None when off or not measured."""
    if not settings.on or size_bytes is None:
        return None
    return 100.0 * size_bytes / (settings.limit_mb * MB)


def size_level(size_bytes: int | None, settings: DbSizeSettings) -> str | None:
    """`ok`, `high` or `critical`; None when the watch is off or there is no measurement."""
    pct = size_pct(size_bytes, settings)
    if pct is None:
        return None
    if pct >= settings.crit_pct:
        return "critical"
    if pct >= settings.warn_pct:
        return "high"
    return "ok"


def measure(
    conn: psycopg.Connection, settings: DbSizeSettings, *, now: datetime | None = None
) -> dict[str, Any]:
    """Read the size and the five largest tables (no lead data: table names and byte counts)."""
    size = int(conn.execute(_SIZE_SQL).fetchone()[0])  # type: ignore[index]
    largest = [{"table": str(name), "bytes": int(n)} for name, n in conn.execute(_LARGEST_SQL).fetchall()]
    pct = size_pct(size, settings)
    return {
        "size_bytes": size,
        "size_mb": round(size / MB, 1),
        "limit_mb": settings.limit_mb,
        "warn_pct": settings.warn_pct,
        "crit_pct": settings.crit_pct,
        "pct": None if pct is None else round(pct, 1),
        "level": size_level(size, settings),
        "largest": largest,
        "measured_at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
    }


def measure_and_record(
    conn: psycopg.Connection, settings: DbSizeSettings, *, now: datetime | None = None
) -> dict[str, Any] | None:
    """Inside the caller's open transaction: measure, store in `sync_state` and log, under a
    savepoint, so a failure is logged and returned as `{"error": ...}` and never fails the
    caller. None when the watch is off (nothing is measured)."""
    if not settings.on:
        return None
    try:
        with conn.transaction():  # a savepoint inside the caller's transaction
            detail = measure(conn, settings, now=now)
            bookkeeping.put_state(conn, LANE, SOURCE, watermark=None, detail=detail)
    except psycopg.Error as exc:
        log.warning("database size: could not be measured (%s); the run goes on", type(exc).__name__)
        return {"error": type(exc).__name__}
    largest = ", ".join(f"{t['table']} {t['bytes'] / MB:.1f} MB" for t in detail["largest"])
    line = "database size: %.1f MB of %d MB (%.1f%%, %s); largest: %s"
    args = (detail["size_mb"], settings.limit_mb, detail["pct"], detail["level"], largest)
    if detail["level"] == "ok":
        log.info(line, *args)
    else:
        log.warning(line, *args)
    return detail
