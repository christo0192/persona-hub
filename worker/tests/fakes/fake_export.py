"""A stand-in for the BigQuery export client: tables are kept in memory. Used instead of the real
client in every test (the real export has never run)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import IO

from hub_worker.app_export import Column


class FakeExportClient:
    def __init__(self, existing: Sequence[str] = ()) -> None:
        # full name -> rows; columns per table
        self.tables: dict[str, list[dict]] = {name: [] for name in existing}
        self.columns: dict[str, list[Column]] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_on: set[str] = set()

    def replace_table(self, table: str, columns: Sequence[Column], ndjson: IO[bytes]) -> None:
        self.calls.append(("replace", table))
        if table in self.fail_on:
            raise RuntimeError("invented load failure")
        self.tables[table] = [json.loads(line) for line in ndjson.read().splitlines() if line.strip()]
        self.columns[table] = list(columns)

    def append_rows(self, table: str, columns: Sequence[Column], ndjson: IO[bytes]) -> None:
        self.calls.append(("append", table))
        if table in self.fail_on:
            raise RuntimeError("invented load failure")
        rows = [json.loads(line) for line in ndjson.read().splitlines() if line.strip()]
        self.tables.setdefault(table, []).extend(rows)
        self.columns[table] = list(columns)

    def copy_table(self, source: str, destination: str) -> None:
        self.calls.append(("copy", destination))
        self.tables[destination] = [dict(r) for r in self.tables[source]]

    def list_tables(self, dataset: str) -> list[str]:
        self.calls.append(("list", dataset))
        return sorted(n.rsplit(".", 1)[1] for n in self.tables if n.rsplit(".", 1)[0] == dataset)

    def delete_table(self, table: str) -> None:
        self.calls.append(("delete", table))
        self.tables.pop(table, None)
