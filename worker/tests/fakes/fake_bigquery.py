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

    def dry_run(self, sql: str, params: Sequence[Param], *, location: str) -> int:
        self.calls.append(Call("dry", sql, self._params(params), location))
        if self.fail_dry is not None:
            raise self.fail_dry
        return self._bytes(sql)

    def run(
        self, sql: str, params: Sequence[Param], *, location: str, maximum_bytes_billed: int
    ) -> tuple[list[dict[str, Any]], int, int]:
        p = self._params(params)
        self.calls.append(Call("run", sql, p, location, maximum_bytes_billed))
        if self.fail_run is not None:
            raise self.fail_run
        n = self._bytes(sql)
        return list(self.respond(sql, p)), n, self.billed if self.billed is not None else n

    def runs(self) -> list[Call]:
        return [c for c in self.calls if c.kind == "run"]

    def tables(self) -> set[str]:
        """Every backquoted name in every query sent."""
        return {t for c in self.calls for t in TABLE_IN_SQL.findall(c.sql)}


class HttpError(Exception):
    """Shaped like google.api_core exceptions: an HTTP `code` and `errors`."""

    def __init__(self, code: int, message: str = "error", reasons: tuple[str, ...] = ()) -> None:
        super().__init__(f"{code} {message}")
        self.code = code
        self.errors = [{"reason": r} for r in reasons]


class TransportError(Exception):
    """Named like google.auth's transport error."""
