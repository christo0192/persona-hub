"""Connections and the one transaction helper.

Rules every module in this package follows:
- SQL text is a constant in code. Values travel only as parameters (%s); identifiers (schema,
  table and column names) are fixed in the statement text. Nothing is built from data.
- Connections are opened in autocommit mode with server-side prepared statements switched off,
  so they work behind a transaction-mode pooler (design 5.5), and every unit of work runs inside
  `transaction()`, which opens BEGIN ... COMMIT and sets the timeouts for that transaction only.
- The worker reaches tables only through the views in schema `worker` (migration
  20261202000600); `search_path` is empty inside a transaction, so every name is qualified.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from psycopg import errors as pg_errors
from psycopg.pq import TransactionStatus

from hub_worker.db.settings import DbSettings


@dataclass(frozen=True)
class Timeouts:
    statement_ms: int = 30_000
    lock_ms: int = 10_000
    idle_in_transaction_ms: int = 300_000

    @classmethod
    def from_settings(cls, settings: DbSettings, *, facts: bool = False) -> Timeouts:
        return cls(
            statement_ms=settings.facts_statement_timeout_ms if facts else settings.statement_timeout_ms,
            lock_ms=settings.lock_timeout_ms,
            idle_in_transaction_ms=settings.idle_in_transaction_timeout_ms,
        )


DEFAULT_TIMEOUTS = Timeouts()

_SET_LOCAL = (
    "select pg_catalog.set_config('statement_timeout', %s, true),"
    " pg_catalog.set_config('lock_timeout', %s, true),"
    " pg_catalog.set_config('idle_in_transaction_session_timeout', %s, true),"
    " pg_catalog.set_config('search_path', '', true)"
)


def connect(
    url: str,
    *,
    application_name: str = "hub-worker",
    connect_timeout_s: int = 10,
) -> psycopg.Connection:
    """An autocommit connection with prepared statements off (pooler safe)."""
    return psycopg.connect(
        url,
        autocommit=True,
        prepare_threshold=None,
        connect_timeout=connect_timeout_s,
        application_name=application_name,
    )


def connect_from(settings: DbSettings, *, session: bool = False) -> psycopg.Connection:
    return connect(
        settings.session_url if session else settings.database_url,
        application_name=settings.application_name,
        connect_timeout_s=settings.connect_timeout_s,
    )


@contextmanager
def transaction(
    conn: psycopg.Connection, timeouts: Timeouts = DEFAULT_TIMEOUTS
) -> Iterator[psycopg.Connection]:
    """BEGIN ... COMMIT on `conn` with the timeouts set for this transaction only.

    Rolls back on any exception and re-raises it. Does not nest: every caller owns exactly one
    transaction, which keeps the unit of work obvious and makes "a failure leaves the previous
    data in place" true by construction.
    """
    if not conn.autocommit:
        raise RuntimeError("transaction() needs an autocommit connection (use hub_worker.db.connect)")
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("transaction() does not nest; the connection is already in a transaction")
    with conn.transaction():
        conn.execute(
            _SET_LOCAL,
            [str(timeouts.statement_ms), str(timeouts.lock_ms), str(timeouts.idle_in_transaction_ms)],
        )
        yield conn


_TRANSIENT = (
    pg_errors.SerializationFailure,
    pg_errors.DeadlockDetected,
    pg_errors.LockNotAvailable,
    pg_errors.AdminShutdown,
    pg_errors.CrashShutdown,
    pg_errors.CannotConnectNow,
    pg_errors.TooManyConnections,
    pg_errors.IdleInTransactionSessionTimeout,
)


def is_transient(exc: BaseException) -> bool:
    """True for errors worth retrying with backoff (design 4.7): lost or refused connections,
    lock and serialization conflicts. Constraint, permission and syntax errors are not."""
    if isinstance(exc, _TRANSIENT):
        return True
    # A dropped connection surfaces as OperationalError without a SQLSTATE.
    return isinstance(exc, psycopg.OperationalError) and getattr(exc, "sqlstate", None) is None
