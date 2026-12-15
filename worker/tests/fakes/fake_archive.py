"""A fake archive writer for tests: no network, no BigQuery library. It keeps the tables it was
given (or created) and every load, and can be told to fail. Every name is invented."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import IO, Any

from hub_worker.archive.schema import Field
from hub_worker.archive.writer import ArchiveForbidden, ArchiveLoadFailed, ArchiveMissing, TableShape


def shape_of(fields: Sequence[Field]) -> list[TableShape]:
    """The columns a table created from `fields` reports."""
    return [TableShape(f.name, f.type, f.mode, tuple(shape_of(f.fields))) for f in fields]


@dataclass
class FakeArchiveWriter:
    tables: dict[str, list[TableShape]] = field(default_factory=dict)
    views: dict[str, str] = field(default_factory=dict)
    loads: list[tuple[str, list[str], bytes]] = field(default_factory=list)
    fail_load_at: int | None = None  # the load (1 = first) that fails
    forbid_create: bool = False
    forbid_read: bool = False
    no_dataset: bool = False
    described: list[str] = field(default_factory=list)
    # table -> what would make it lose rows ("table expiration", "partition expiration")
    expiring: dict[str, str] = field(default_factory=dict)

    def expiry(self, table: str) -> str | None:
        if self.forbid_read:
            raise ArchiveForbidden("Forbidden")
        return self.expiring.get(table)

    def describe(self, table: str) -> list[TableShape] | None:
        self.described.append(table)
        if self.forbid_read:
            raise ArchiveForbidden("Forbidden")
        if table in self.views:
            return []
        return self.tables.get(table)

    def append(self, table: str, fields: Sequence[Field], ndjson: IO[bytes]) -> str:
        if table not in self.tables:
            raise ArchiveMissing("NotFound")
        n = len(self.loads) + 1
        mode = getattr(ndjson, "mode", None)
        if mode is not None and mode not in ("rb", "r+b", "rb+"):  # the library's own rule, kept here
            raise ValueError(f"a load stream must be opened read-binary, not {mode!r}")
        try:
            from google.cloud.bigquery.client import _check_mode
        except ImportError:  # the library is optional; without it the check is skipped
            _check_mode = None
        if _check_mode is not None:
            _check_mode(ndjson)  # the real library would refuse a stream it cannot upload
        data = ndjson.read()
        if self.fail_load_at == n:
            self.fail_load_at = None
            raise ArchiveLoadFailed("reported 1 errors", f"job_{n:03d}", ["invalid"])
        self.loads.append((table, [f.name for f in fields], data))
        return f"job_{n:03d}"

    def create_table(
        self, table: str, fields: Sequence[Field], *, partition_field: str | None,
        cluster_fields: Sequence[str], description: str,
    ) -> None:  # fmt: skip
        if self.no_dataset:
            raise ArchiveMissing("NotFound")
        if self.forbid_create:
            raise ArchiveForbidden("Forbidden")
        self.tables[table] = shape_of(fields)

    def create_view(self, view: str, sql: str) -> None:
        if self.forbid_create:
            raise ArchiveForbidden("Forbidden")
        self.views[view] = sql

    def rows(self, table: str) -> list[dict[str, Any]]:
        """Every row loaded into `table`, decimals kept."""
        return [json.loads(line, parse_float=Decimal) for t, _f, data in self.loads if t == table
                for line in data.splitlines() if line]  # fmt: skip
