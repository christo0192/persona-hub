"""A fake of the warehouse archive's read-back (the proof and fetch queries of
hub_worker.archive.reader): rows as the archive table holds them, filtered by the day partitions
and lead ids asked for, the proof's stored digest computed from the bytes held (as the real
query's TO_HEX(SHA256(doc_json))). No network, no BigQuery library. Every value is invented."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from hub_worker.archive.reader import ArchivedRow, Proof


@dataclass
class FakeArchiveReads:
    rows: list[dict[str, Any]] = field(default_factory=list)
    proof_calls: list[tuple[list[str], list[date]]] = field(default_factory=list)
    fetch_calls: list[tuple[list[str], list[date]]] = field(default_factory=list)
    fail: Exception | None = None  # raised by the next read (then cleared)

    def load(self, loaded: Iterable[dict[str, Any]]) -> None:
        """Rows as a load job wrote them (the fake writer's `rows`): archived_at becomes a time."""
        for r in loaded:
            at = r["archived_at"]
            self.rows.append({**r, "archived_at": datetime.fromisoformat(at) if isinstance(at, str) else at})

    def _check(self) -> None:
        if self.fail is not None:
            exc, self.fail = self.fail, None
            raise exc

    def _on(self, ids: Iterable[str], days: Iterable[date]) -> list[dict[str, Any]]:
        wanted, on_days = set(ids), set(days)
        return [
            r
            for r in self.rows
            if r["lead_id"] in wanted and r["archived_at"].astimezone(UTC).date() in on_days
        ]

    def proofs(self, ids: Iterable[str], days: Iterable[date]) -> dict[str, list[Proof]]:
        ids, days = sorted(set(ids)), sorted(set(days))
        self.proof_calls.append((ids, days))
        self._check()
        out: dict[str, list[Proof]] = {}
        for r in self._on(ids, days):
            held = hashlib.sha256(str(r["doc_json"]).encode("utf-8")).hexdigest()
            out.setdefault(r["lead_id"], []).append(Proof(str(r["content_digest"]), held))
        return out

    def fetch(self, ids: Iterable[str], days: Iterable[date]) -> dict[str, ArchivedRow]:
        ids, days = sorted(set(ids)), sorted(set(days))
        self.fetch_calls.append((ids, days))
        self._check()
        latest: dict[str, dict[str, Any]] = {}
        by_id = sorted(self._on(ids, days), key=lambda r: r["snapshot_id"])
        for r in sorted(by_id, key=lambda r: r["archived_at"], reverse=True):  # archived_at desc, then id
            latest.setdefault(r["lead_id"], r)
        return {
            lead: ArchivedRow(
                lead,
                r["archived_at"],
                str(r["snapshot_id"]),
                int(r["schema_version"]),
                str(r["content_digest"]),
                str(r["doc_json"]),
            )
            for lead, r in latest.items()
        }
