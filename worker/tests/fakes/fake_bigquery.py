"""A fake BigQuery client for tests: no network and no BigQuery library.

It implements the two methods `BigQueryRunner` needs, records every call, and answers rows
through a responder chosen by the test. Every name in the data it returns is invented.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from hub_worker.sources.bq_runner import Param

Responder = Callable[[str, dict[str, Any]], list[dict[str, Any]]]
TABLE_IN_SQL = re.compile(r"`([^`]+)`")


@dataclass
class Call:
    kind: str  # "dry" or "run"
    sql: str
    params: dict[str, Any]
    location: str
    maximum_bytes_billed: int | None = None
    timeout_s: float | None = None  # the time the caller gave (None: none given)


@dataclass
class FakeBigQuery:
    respond: Responder = field(default=lambda sql, params: [])
    dry_bytes: int | Callable[[str], int] = 1_000_000
    billed: int | None = None  # default: the dry-run bytes
    fail_dry: BaseException | None = None
    fail_run: BaseException | None = None
    calls: list[Call] = field(default_factory=list)

    @staticmethod
    def _params(params: Sequence[Param]) -> dict[str, Any]:
        return {p.name: p.value for p in params}

    def _bytes(self, sql: str) -> int:
        return self.dry_bytes(sql) if callable(self.dry_bytes) else self.dry_bytes

    def dry_run(
        self, sql: str, params: Sequence[Param], *, location: str, timeout_s: float | None = None
    ) -> int:
        self.calls.append(Call("dry", sql, self._params(params), location, timeout_s=timeout_s))
        if self.fail_dry is not None:
            raise self.fail_dry
        return self._bytes(sql)

    def run(
        self, sql: str, params: Sequence[Param], *, location: str, maximum_bytes_billed: int,
        timeout_s: float | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]:  # fmt: skip
        p = self._params(params)
        self.calls.append(Call("run", sql, p, location, maximum_bytes_billed, timeout_s))
        if self.fail_run is not None:
            raise self.fail_run
        n = self._bytes(sql)
        return list(self.respond(sql, p)), n, self.billed if self.billed is not None else n

    def runs(self) -> list[Call]:
        return [c for c in self.calls if c.kind == "run"]

    def tables(self) -> set[str]:
        """Every backquoted name in every query sent."""
        return {t for c in self.calls for t in TABLE_IN_SQL.findall(c.sql)}


@dataclass
class TranscriptTableRow:
    call_id: str
    transcript_id: str
    hubspot_id: str
    at: Any  # the source call time (the partition column)
    text: str


class TranscriptTable(FakeBigQuery):
    """A fake client over a few invented transcript rows: a text query (one with `call_ids`) gets
    the rows inside its bounds (`call_window_start`, and `call_window_end` when given) whose ids
    are in its lists, and is said to scan `per_call` bytes per call id asked; any other query
    (a detect poll) returns no rows and scans `other_bytes`."""

    def __init__(self, rows: Sequence[TranscriptTableRow], per_call: int = 10_000_000,
                 other_bytes: int = 5_000_000) -> None:  # fmt: skip
        super().__init__()
        self.rows = list(rows)
        self.per_call = per_call
        self.other_bytes = other_bytes

    def _size(self, p: dict[str, Any]) -> int:
        return self.per_call * max(1, len(p["call_ids"])) if "call_ids" in p else self.other_bytes

    def _select(self, p: dict[str, Any]) -> list[dict[str, Any]]:
        if "call_ids" not in p:
            return []
        out = []
        for r in self.rows:
            if r.at < p["call_window_start"] or ("call_window_end" in p and r.at >= p["call_window_end"]):
                continue
            ids = (
                r.call_id in p["call_ids"],
                r.transcript_id in p["transcript_ids"],
                r.hubspot_id in p["hubspot_ids"],
            )
            if all(ids):
                out.append(
                    {"call_id": r.call_id, "transcript_id": r.transcript_id, "hubspot_id": r.hubspot_id,
                     "transcript_text": r.text}
                )  # fmt: skip
        return out

    def dry_run(self, sql: str, params: Sequence[Param], *, location: str) -> int:
        p = self._params(params)
        self.calls.append(Call("dry", sql, p, location))
        return self._size(p)

    def run(
        self, sql: str, params: Sequence[Param], *, location: str, maximum_bytes_billed: int
    ) -> tuple[list[dict[str, Any]], int, int]:
        p = self._params(params)
        self.calls.append(Call("run", sql, p, location, maximum_bytes_billed))
        n = self._size(p)
        return self._select(p), n, n

    def text_runs(self) -> list[Call]:
        return [c for c in self.runs() if "call_ids" in c.params]


class HttpError(Exception):
    """Shaped like google.api_core exceptions: an HTTP `code` and `errors`."""

    def __init__(self, code: int, message: str = "error", reasons: tuple[str, ...] = ()) -> None:
        super().__init__(f"{code} {message}")
        self.code = code
        self.errors = [{"reason": r} for r in reasons]


class TransportError(Exception):
    """Named like google.auth's transport error."""
