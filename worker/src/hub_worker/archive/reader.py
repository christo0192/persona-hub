"""Reading the warehouse archive back: the proof query and the fetch query.

Both go through the read-only query runner (`sources.bq_runner`): one SELECT, dry run first, the
per-query cap HUB_BQ_ARCHIVE_QUERY_MAX_BYTES and, in the long-running worker, the day account's
`archive` allowance (HUB_BQ_DAY_ARCHIVE_MAX_BYTES). The table name comes from the private sources
file and is checked before it is placed in the text; every value is a query parameter. Both
queries always carry `DATE(archived_at) IN UNNEST(@days)`, so they read only the day partitions
the caller names (the days of the marks), and `lead_id IN UNNEST(@ids)`, which the clustering
narrows further.

- proof: for each snapshot row of the given leads on the given days, the digest the row was
  written with and the SHA-256 of the `doc_json` the warehouse holds now. A lead is proven only
  when the stored digest equals the digest of its current database document (the caller's test).
- fetch: the latest snapshot of each given lead on the given days, with the columns a restore
  needs (`doc_json` and its keys); the typed columns are never read back.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from hub_worker.config import ConfigError
from hub_worker.sources.bq_day import ARCHIVE
from hub_worker.sources.bq_runner import BigQueryRunner, Param
from hub_worker.sources.settings import checked_table

MAX_IDS = 1000  # lead ids in one query
MAX_DAYS = 400  # day partitions in one query

PROOF_SQL = (
    "SELECT lead_id, content_digest, TO_HEX(SHA256(doc_json)) AS stored_digest\n"
    "FROM `{table}`\n"
    "WHERE DATE(archived_at) IN UNNEST(@days)\n"
    "  AND lead_id IN UNNEST(@ids)"
)
FETCH_SQL = (
    "SELECT lead_id, archived_at, snapshot_id, schema_version, content_digest, doc_json\n"
    "FROM `{table}`\n"
    "WHERE DATE(archived_at) IN UNNEST(@days)\n"
    "  AND lead_id IN UNNEST(@ids)\n"
    "QUALIFY ROW_NUMBER() OVER (PARTITION BY lead_id ORDER BY archived_at DESC, snapshot_id) = 1"
)


@dataclass(frozen=True)
class Proof:
    """One snapshot row's digests: as written (`content_digest`) and of the bytes held now."""

    content_digest: str
    stored_digest: str

    @property
    def intact(self) -> bool:
        return self.content_digest == self.stored_digest


@dataclass(frozen=True)
class ArchivedRow:
    lead_id: str
    archived_at: Any
    snapshot_id: str
    schema_version: int
    content_digest: str
    doc_json: str


def _args(ids: Iterable[str], days: Iterable[date]) -> tuple[list[str], list[date]]:
    id_list = sorted({str(i) for i in ids})
    given = list(days)
    if any(not isinstance(d, date) or isinstance(d, datetime) for d in given):
        raise ValueError("archive days must be dates (the partition days), not times")
    day_list = sorted(set(given))
    if not id_list or not day_list:
        raise ValueError("an archive read needs at least one lead id and one day")
    if len(id_list) > MAX_IDS or len(day_list) > MAX_DAYS:
        raise ValueError(f"an archive read takes at most {MAX_IDS} lead ids and {MAX_DAYS} days")
    return id_list, day_list


def _params(ids: Sequence[str], days: Sequence[date]) -> list[Param]:
    return [Param("days", "DATE", list(days), array=True), Param("ids", "STRING", list(ids), array=True)]


class ArchiveReader:
    """The two read-back queries on one archive table, through a runner counting against the
    day account's `archive` allowance."""

    def __init__(self, runner: BigQueryRunner, table: str) -> None:
        if runner.kind != ARCHIVE:
            raise ValueError("the archive reader needs a runner of the day account's archive allowance")
        self.runner = runner
        self.table = checked_table(table, "archive.table")
        self.proof_sql = PROOF_SQL.format(table=self.table)
        self.fetch_sql = FETCH_SQL.format(table=self.table)

    def proofs(self, ids: Iterable[str], days: Iterable[date]) -> dict[str, list[Proof]]:
        """Every snapshot row of the given leads on the given days, by lead (leads without a row
        are absent)."""
        id_list, day_list = _args(ids, days)
        rows = self.runner.query("archive_proof", self.proof_sql, _params(id_list, day_list))
        out: dict[str, list[Proof]] = {}
        for r in rows:
            out.setdefault(str(r["lead_id"]), []).append(
                Proof(str(r["content_digest"]), str(r["stored_digest"]))
            )
        return out

    def fetch(self, ids: Iterable[str], days: Iterable[date]) -> dict[str, ArchivedRow]:
        """The latest snapshot of each given lead on the given days (leads without one are absent)."""
        id_list, day_list = _args(ids, days)
        rows = self.runner.query("archive_fetch", self.fetch_sql, _params(id_list, day_list))
        return {str(r["lead_id"]): _row(r) for r in rows}


def _row(r: Mapping[str, Any]) -> ArchivedRow:
    return ArchivedRow(
        lead_id=str(r["lead_id"]),
        archived_at=r["archived_at"],
        snapshot_id=str(r["snapshot_id"]),
        schema_version=int(r["schema_version"]),
        content_digest=str(r["content_digest"]),
        doc_json=str(r["doc_json"]),
    )


def build_archive_reader(
    table: str, query_max_bytes: int, env: Mapping[str, str] | None, account: Any
) -> ArchiveReader:
    """The reader on the read key (HUB_BQ_CREDENTIALS, HUB_BQ_PROJECT, HUB_BQ_LOCATION), counting
    against `account`'s archive allowance, which the account must hold. Nothing connects until
    the first query."""
    from hub_worker.sources.bq_runner import LazyGoogleClient
    from hub_worker.sources.settings import load_bq_connection
    from hub_worker.workdays import IST

    if account is None or ARCHIVE not in getattr(account, "kinds", ()):
        raise ConfigError("the archive reader needs a day account with the archive allowance")
    conn = load_bq_connection(env)
    runner = BigQueryRunner(
        LazyGoogleClient(conn.project, conn.credentials_path, conn.location), conn.location, query_max_bytes,
        account.limit(ARCHIVE), day_zone=IST, account=account, kind=ARCHIVE,
    )  # fmt: skip
    return ArchiveReader(runner, table)
