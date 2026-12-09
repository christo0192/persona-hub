"""The chat's database calls: the worker's own security-definer functions, nothing else.

The worker never reads the chat table itself and never learns a lead id or a user id: it claims a
request id and a question, asks `worker.chat_context` (which re-checks the asker's access and
builds the context from that one lead) and `worker.chat_group` (aggregate figures, optional and
under its own short timeout), and writes through the fenced `worker.chat_*` functions. Every write
is fenced on the request being running under this worker id; a lost fence returns false.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol

import psycopg
from psycopg.types.json import Jsonb

from hub_worker.db import queue
from hub_worker.db.connection import Timeouts, transaction

# worker.chat_context is budgeted at 3 seconds (a slow context must not hold the slot)
CONTEXT_TIMEOUTS = Timeouts(statement_ms=3000, lock_ms=3000)


class ChatStore(Protocol):
    def claim(self, conn: Any, worker_id: str, lease_s: int, queue_max_s: int) -> dict[str, Any] | None: ...
    def set_question(self, conn: Any, request_id: int, worker_id: str, question: str) -> bool: ...
    def context(
        self, conn: Any, request_id: int, worker_id: str, opts: dict[str, Any]
    ) -> dict[str, Any] | None: ...
    def group(
        self, conn: Any, request_id: int, worker_id: str, opts: dict[str, Any], timeout_s: float
    ) -> dict[str, Any] | None: ...
    def heartbeat(
        self, conn: Any, request_id: int, worker_id: str, lease_s: int, progress: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> bool: ...  # fmt: skip
    def finish(
        self, conn: Any, request_id: int, worker_id: str, state: str, answer: dict[str, Any] | None,
        fail_reason: str | None, run: dict[str, Any],
    ) -> bool: ...  # fmt: skip
    def paused_until(self, conn: Any) -> datetime | None: ...
    def pause(self, conn: Any, until: datetime) -> None: ...
    def put_status(self, conn: Any, detail: dict[str, Any]) -> None: ...


def _one(conn: psycopg.Connection, sql: str, params: list[Any], timeouts: Timeouts | None = None) -> Any:
    with transaction(conn, timeouts) if timeouts is not None else transaction(conn):
        row = conn.execute(sql, params).fetchone()
    return None if row is None else row[0]


class DbChatStore:
    """`ChatStore` on the worker's database role."""

    def claim(
        self, conn: psycopg.Connection, worker_id: str, lease_s: int, queue_max_s: int
    ) -> dict[str, Any] | None:
        got = _one(
            conn,
            "select worker.chat_claim(%s::text, %s::integer, %s::integer)",
            [worker_id, lease_s, queue_max_s],
        )
        return dict(got) if isinstance(got, dict) else None

    def set_question(self, conn: psycopg.Connection, request_id: int, worker_id: str, question: str) -> bool:
        return bool(
            _one(
                conn,
                "select worker.chat_set_question(%s::bigint, %s::text, %s::text)",
                [request_id, worker_id, question],
            )
        )

    def context(
        self, conn: psycopg.Connection, request_id: int, worker_id: str, opts: dict[str, Any]
    ) -> dict[str, Any] | None:
        """The context, `{"refused": reason}`, or None when the fence was lost."""
        got = _one(
            conn,
            "select worker.chat_context(%s::bigint, %s::text, %s::jsonb)",
            [request_id, worker_id, Jsonb(opts)],
            CONTEXT_TIMEOUTS,
        )
        return dict(got) if isinstance(got, dict) else None

    def group(
        self,
        conn: psycopg.Connection,
        request_id: int,
        worker_id: str,
        opts: dict[str, Any],
        timeout_s: float,
    ) -> dict[str, Any] | None:
        got = _one(
            conn,
            "select worker.chat_group(%s::bigint, %s::text, %s::jsonb)",
            [request_id, worker_id, Jsonb(opts)],
            Timeouts(
                statement_ms=max(100, round(timeout_s * 1000)), lock_ms=max(100, round(timeout_s * 1000))
            ),
        )
        return dict(got) if isinstance(got, dict) else None

    def heartbeat(
        self,
        conn: psycopg.Connection,
        request_id: int,
        worker_id: str,
        lease_s: int,
        progress: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> bool:
        got = _one(
            conn,
            "select worker.chat_heartbeat(%s::bigint, %s::text, %s::integer, %s::text, %s::jsonb)",
            [request_id, worker_id, lease_s, progress, Jsonb(detail) if detail is not None else None],
        )
        return bool(got.get("held")) if isinstance(got, dict) else bool(got)

    def finish(
        self,
        conn: psycopg.Connection,
        request_id: int,
        worker_id: str,
        state: str,
        answer: dict[str, Any] | None,
        fail_reason: str | None,
        run: dict[str, Any],
    ) -> bool:
        return bool(
            _one(
                conn,
                "select worker.chat_finish(%s::bigint, %s::text, %s::text, %s::jsonb, %s::text, %s::jsonb)",
                [
                    request_id,
                    worker_id,
                    state,
                    Jsonb(answer) if answer is not None else None,
                    fail_reason,
                    Jsonb(run),
                ],
            )
        )

    def paused_until(self, conn: psycopg.Connection) -> datetime | None:
        paused, until = queue.paused_until(conn)
        if not paused:
            return None
        return until or datetime.max.replace(tzinfo=UTC)  # a damaged flag: paused with no end

    def pause(self, conn: psycopg.Connection, until: datetime) -> None:
        paused, current = queue.paused_until(conn)
        if paused and current is not None and current >= until:
            return  # a longer pause is already set
        queue.pause_claims(conn, until, delay_queued=False)

    def put_status(self, conn: psycopg.Connection, detail: dict[str, Any]) -> None:
        from hub_worker.db import bookkeeping

        with transaction(conn):
            bookkeeping.put_state(conn, "analysis", "chat", watermark=None, detail=detail)

    # housekeeping (also used with chat off: the functions may not exist then)
    def reclaim(self, conn: psycopg.Connection) -> dict[str, Any]:
        got = _one(conn, "select worker.chat_reclaim()", [])
        return dict(got) if isinstance(got, dict) else {}

    def prune(self, conn: psycopg.Connection, keep_days: int) -> dict[str, Any]:
        got = _one(conn, "select worker.prune_chat(%s::integer)", [keep_days])
        return dict(got) if isinstance(got, dict) else {}
