"""The chat transcript store's database calls: the worker's security-definer functions only.

Every function keyed by a request is fenced in the database (the request must be running under
this worker id; a lost fence returns null) and re-checks the asker's scope there. The worker
never names a lead for a write: the request's lead (or, for the analysis hand-off, the call's own
lead) is taken in SQL. The puts take `StoredCall` values only (a plain string is a TypeError), so
nothing but masked, scanned text can be sent.

Timeouts: the plan and the passage read 3 s, the puts 5 s, the hand-off's question 3 s.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

import psycopg
from psycopg.types.json import Jsonb

from hub_worker.chat.transcripts import StoredCall
from hub_worker.db.connection import Timeouts, transaction

READ_TIMEOUTS = Timeouts(statement_ms=3000, lock_ms=3000)
PUT_TIMEOUTS = Timeouts(statement_ms=5000, lock_ms=5000)
WANT_TIMEOUTS = Timeouts(statement_ms=3000, lock_ms=3000)
PUT_MAX_CALLS = 10


class TxStore(Protocol):
    def plan(
        self, conn: Any, request_id: int, worker_id: str, opts: Mapping[str, Any]
    ) -> dict[str, Any] | None: ...
    def put(self, conn: Any, request_id: int, worker_id: str, fill_token: str,
            calls: Sequence[StoredCall]) -> dict[str, Any] | None: ...  # fmt: skip
    def fill_done(self, conn: Any, request_id: int, worker_id: str, fill_token: str,
                  result: Mapping[str, Any]) -> bool: ...  # fmt: skip
    def transcript(self, conn: Any, request_id: int, worker_id: str,
                   opts: Mapping[str, Any]) -> dict[str, Any] | None: ...  # fmt: skip
    def handoff_want(self, conn: Any, keys: Sequence[Mapping[str, str]]) -> list[str]: ...
    def handoff_put(self, conn: Any, calls: Sequence[StoredCall]) -> dict[str, Any]: ...


def _one(conn: psycopg.Connection, sql: str, params: list[Any], timeouts: Timeouts) -> Any:
    with transaction(conn, timeouts):
        row = conn.execute(sql, params).fetchone()
    return None if row is None else row[0]


def _calls_json(calls: Sequence[StoredCall]) -> list[dict[str, Any]]:
    out = []
    for c in calls:
        if not isinstance(c, StoredCall):
            raise TypeError("the transcript store takes StoredCall values only")
        out.append(c.as_json())
    if len(out) > PUT_MAX_CALLS:
        raise ValueError(f"at most {PUT_MAX_CALLS} calls per put")
    return out


class DbTxStore:
    """`TxStore` on the worker's database role (the functions of the transcript migration)."""

    def plan(
        self, conn: psycopg.Connection, request_id: int, worker_id: str, opts: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        got = _one(conn, "select worker.chat_tx_plan(%s::bigint, %s::text, %s::jsonb)",
                   [request_id, worker_id, Jsonb(dict(opts))], READ_TIMEOUTS)  # fmt: skip
        return dict(got) if isinstance(got, dict) else None

    def put(
        self, conn: psycopg.Connection, request_id: int, worker_id: str, fill_token: str,
        calls: Sequence[StoredCall],
    ) -> dict[str, Any] | None:  # fmt: skip
        body = _calls_json(calls)
        got = _one(conn, "select worker.chat_tx_put(%s::bigint, %s::text, %s::uuid, %s::jsonb)",
                   [request_id, worker_id, fill_token, Jsonb(body)], PUT_TIMEOUTS)  # fmt: skip
        return dict(got) if isinstance(got, dict) else None

    def fill_done(
        self, conn: psycopg.Connection, request_id: int, worker_id: str, fill_token: str,
        result: Mapping[str, Any],
    ) -> bool:  # fmt: skip
        got = _one(conn, "select worker.chat_tx_fill_done(%s::bigint, %s::text, %s::uuid, %s::jsonb)",
                   [request_id, worker_id, fill_token, Jsonb(dict(result))], READ_TIMEOUTS)  # fmt: skip
        return bool(got)

    def transcript(
        self, conn: psycopg.Connection, request_id: int, worker_id: str, opts: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        got = _one(conn, "select worker.chat_transcript(%s::bigint, %s::text, %s::jsonb)",
                   [request_id, worker_id, Jsonb(dict(opts))], READ_TIMEOUTS)  # fmt: skip
        return dict(got) if isinstance(got, dict) else None

    def handoff_want(self, conn: psycopg.Connection, keys: Sequence[Mapping[str, str]]) -> list[str]:
        got = _one(conn, "select worker.chat_tx_handoff_want(%s::jsonb)",
                   [Jsonb([dict(k) for k in keys][:PUT_MAX_CALLS])], WANT_TIMEOUTS)  # fmt: skip
        want = got.get("want") if isinstance(got, dict) else None
        return [str(x) for x in want if isinstance(x, str)] if isinstance(want, list) else []

    def handoff_put(self, conn: psycopg.Connection, calls: Sequence[StoredCall]) -> dict[str, Any]:
        body = _calls_json(calls)
        got = _one(conn, "select worker.chat_tx_handoff_put(%s::jsonb)", [Jsonb(body)], PUT_TIMEOUTS)
        return dict(got) if isinstance(got, dict) else {}

    # housekeeping and figures (not keyed by a request; counts only)
    def prune(self, conn: psycopg.Connection, masker: str) -> dict[str, Any]:
        got = _one(conn, "select worker.prune_chat_tx(%s::text)", [masker], Timeouts(statement_ms=60_000))
        return dict(got) if isinstance(got, dict) else {}

    def stats(self, conn: psycopg.Connection) -> dict[str, Any]:
        got = _one(conn, "select worker.chat_tx_stats()", [], READ_TIMEOUTS)
        return dict(got) if isinstance(got, dict) else {}
