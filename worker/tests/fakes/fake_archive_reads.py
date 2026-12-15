"""A fake of the warehouse archive's read-back (the proof and fetch queries of
hub_worker.archive.reader): rows as the archive table holds them, one day partition per read
(the UTC day of `archived_at`), the proof's stored digest computed from the bytes held (as the real
query's TO_HEX(SHA256(doc_json))), the fetch by (lead id, content digest). It can refuse reads of
more than `max_ids` leads for size (`BytesCapExceeded`, as the runner does on the dry run) and fail
the next reads with given errors. No network, no BigQuery library. Every value is invented."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from hub_worker.archive.reader import ArchivedRow, Proof
from hub_worker.sources.bq_runner import BytesCapExceeded


@dataclass
class FakeArchiveReads:
    rows: list[dict[str, Any]] = field(default_factory=list)
    proof_calls: list[tuple[list[str], date]] = field(default_factory=list)
    fetch_calls: list[tuple[list[str], date]] = field(default_factory=list)
    fail: Exception | None = None  # raised by the next read (then cleared)
    fail_always: Exception | None = None  # raised by every read
    max_ids: int | None = None  # a read of more leads is refused for size

    def load(self, loaded: Iterable[dict[str, Any]]) -> None:
        """Rows as a load job wrote them (the fake writer's `rows`): archived_at becomes a time."""
        for r in loaded:
            at = r["archived_at"]
            self.rows.append({**r, "archived_at": datetime.fromisoformat(at) if isinstance(at, str) else at})

    def _check(self, ids: list[str]) -> None:
        if self.fail_always is not None:
            raise self.fail_always
        if self.fail is not None:
            exc, self.fail = self.fail, None
            raise exc
        if self.max_ids is not None and len(ids) > self.max_ids:
            raise BytesCapExceeded("archive_read: over the per-query cap (invented)")

    def _on(self, ids: Iterable[str], day: date) -> list[dict[str, Any]]:
        wanted = set(ids)
        return [
            r for r in self.rows if r["lead_id"] in wanted and r["archived_at"].astimezone(UTC).date() == day
        ]

    def proofs(self, ids: Iterable[str], day: date) -> dict[str, list[Proof]]:
        ids = sorted(set(ids))
        self.proof_calls.append((ids, day))
        self._check(ids)
        out: dict[str, list[Proof]] = {}
        for r in self._on(ids, day):
            held = hashlib.sha256(str(r["doc_json"]).encode("utf-8")).hexdigest()
            out.setdefault(r["lead_id"], []).append(Proof(str(r["content_digest"]), held))
        return out

    def fetch(self, wanted: Mapping[str, str], day: date) -> dict[str, ArchivedRow]:
        ids = sorted(wanted)
        self.fetch_calls.append((ids, day))
        self._check(ids)
        out: dict[str, ArchivedRow] = {}
        for r in sorted(self._on(ids, day), key=lambda r: r["snapshot_id"]):
            if wanted.get(r["lead_id"]) == r["content_digest"]:
                out.setdefault(
                    r["lead_id"],
                    ArchivedRow(
                        r["lead_id"],
                        r["archived_at"],
                        str(r["snapshot_id"]),
                        int(r["schema_version"]),
                        str(r["content_digest"]),
                        str(r["doc_json"]),
                    ),
                )
        return out
