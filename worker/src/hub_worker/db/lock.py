"""Single-instance lock (design 7.12).

On start the process takes a Postgres session advisory lock on a direct, session-mode
connection. If another process holds it, `acquire()` returns False and the caller exits cleanly.
The lock belongs to the database session, so it is released when the holder's connection ends
for any reason: a clean `release()`, the process dying, or the server ending the session.

The holder keeps the connection open and idle for the life of the process. `is_held()` checks
that the session is still alive; if it is not, another process may already hold the lock and
this one must stop.
"""

from __future__ import annotations

import psycopg

from hub_worker.db.connection import connect
from hub_worker.logs import get_logger

log = get_logger(__name__)

# One fixed key for the worker process. Any process that runs worker loops takes this lock.
WORKER_LOCK_KEY = 0x4855_4257_4B52_0001  # fits a signed bigint

_KEEPALIVES = (
    # Server side: notice a vanished worker machine within about two minutes, so the lock frees.
    # Best effort: some platforms do not allow every one of these to be changed.
    ("tcp_keepalives_idle", "30"),
    ("tcp_keepalives_interval", "10"),
    ("tcp_keepalives_count", "6"),
)


class AlreadyRunning(RuntimeError):
    """Another worker process holds the single-instance lock."""


class SingleInstanceLock:
    def __init__(
        self,
        session_url: str,
        *,
        key: int = WORKER_LOCK_KEY,
        application_name: str = "hub-worker-lock",
        connect_timeout_s: int = 10,
    ) -> None:
        self._url = session_url
        self._key = key
        self._app = application_name
        self._timeout = connect_timeout_s
        self._conn: psycopg.Connection | None = None

    def acquire(self) -> bool:
        """Try once, without waiting. True when this process now holds the lock."""
        if self._conn is not None:
            return True
        conn = connect(self._url, application_name=self._app, connect_timeout_s=self._timeout)
        try:
            conn.execute("select pg_catalog.set_config('statement_timeout', '10000', false)")
            for name, value in _KEEPALIVES:
                try:
                    conn.execute("select pg_catalog.set_config(%s, %s, false)", [name, value])
                except psycopg.Error:
                    log.debug("keepalive setting not accepted by this server")
            got = conn.execute("select pg_catalog.pg_try_advisory_lock(%s)", [self._key]).fetchone()
        except BaseException:
            conn.close()
            raise
        if not got or got[0] is not True:
            conn.close()
            return False
        self._conn = conn
        return True

    def acquire_or_raise(self) -> SingleInstanceLock:
        if not self.acquire():
            raise AlreadyRunning("another worker process holds the single-instance lock")
        return self

    def is_held(self) -> bool:
        """True while the session that holds the lock is alive."""
        if self._conn is None or self._conn.closed:
            return False
        try:
            self._conn.execute("select 1")
        except psycopg.Error:
            return False
        return True

    def release(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            if not conn.closed:
                conn.execute("select pg_catalog.pg_advisory_unlock(%s)", [self._key])
        except psycopg.Error:
            pass  # closing the session frees the lock anyway
        finally:
            conn.close()

    def __enter__(self) -> SingleInstanceLock:
        return self.acquire_or_raise()

    def __exit__(self, *exc: object) -> None:
        self.release()
