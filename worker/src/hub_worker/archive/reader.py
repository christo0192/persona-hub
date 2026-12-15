"""Reading the warehouse archive back: the proof query and the fetch query.

Both go through the read-only query runner (`sources.bq_runner`): one SELECT, dry run first, the
per-query cap HUB_BQ_ARCHIVE_QUERY_MAX_BYTES and, in the long-running worker, the day account's
`archive` allowance (HUB_BQ_DAY_ARCHIVE_MAX_BYTES). The table name comes from the private sources
file and is checked before it is placed in the text; every value is a query parameter.

Every query reads ONE day partition: `archived_at >= @day_start AND archived_at < @day_end`, two
scalar TIMESTAMP parameters on the partition column (the UTC day of the marks it is asked about),
so partition pruning is certain and a query's size never grows with the number of days a batch
spans; `lead_id IN UNNEST(@ids)` narrows it further (the table is clustered on lead_id). Callers
group their leads by day.

- proof: for each snapshot row of the given leads on that day, the digest the row was written with
  and the SHA-256 of the `doc_json` the warehouse holds now. A lead is proven only when the stored
  digest equals the digest of its current database document (the caller's test).
- fetch: exactly the row each record points to, by the pair (lead id, content digest), with the
  columns a restore needs (`doc_json` and its keys); never "the latest". The typed columns are
  never read back.

The night's proofs must leave half of the day's archive allowance (`PROOF_KEEP_SHARE`), so the
restores of the day always have room; a proof that would not is refused (`PollReserveRefusal`)
without marking the allowance spent.

`by_halves` runs a read over a list of leads and, when the runner refuses it for size
(`BytesCapExceeded`), tries the two halves, down to single leads; a lead whose own read is refused
is returned apart, for the caller to count and set aside.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from hub_worker.config import ConfigError
from hub_worker.sources.bq_day import ARCHIVE
from hub_worker.sources.bq_runner import BigQueryRunner, BytesCapExceeded, Param
from hub_worker.sources.settings import checked_table

MAX_IDS = 1000  # lead ids in one query
PROOF_KEEP_SHARE = 0.5  # of the day's archive allowance the night's proofs must leave

PROOF_SQL = (
    "SELECT lead_id, content_digest, TO_HEX(SHA256(doc_json)) AS stored_digest\n"
    "FROM `{table}`\n"
    "WHERE archived_at >= @day_start AND archived_at < @day_end\n"
    "  AND lead_id IN UNNEST(@ids)"
)
FETCH_SQL = (
    "SELECT lead_id, archived_at, snapshot_id, schema_version, content_digest, doc_json\n"
    "FROM `{table}`\n"
    "WHERE archived_at >= @day_start AND archived_at < @day_end\n"
    "  AND lead_id IN UNNEST(@ids)\n"
    "  AND CONCAT(lead_id, ':', content_digest) IN UNNEST(@keys)"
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


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """The UTC start of `day` and of the next day: the partition's scalar range."""
    if not isinstance(day, date) or isinstance(day, datetime):
        raise ValueError("an archive day must be a date (the partition day), not a time")
    start = datetime.combine(day, time(0), tzinfo=UTC)
    return start, start + timedelta(days=1)


def _ids(ids: Iterable[str]) -> list[str]:
    id_list = sorted({str(i) for i in ids})
    if not id_list:
        raise ValueError("an archive read needs at least one lead id")
    if len(id_list) > MAX_IDS:
        raise ValueError(f"an archive read takes at most {MAX_IDS} lead ids")
    return id_list


def _params(day: date, ids: Sequence[str], keys: Sequence[str] | None = None) -> list[Param]:
    start, end = day_bounds(day)
    out = [
        Param("day_start", "TIMESTAMP", start),
        Param("day_end", "TIMESTAMP", end),
        Param("ids", "STRING", list(ids), array=True),
    ]
    if keys is not None:
        out.append(Param("keys", "STRING", list(keys), array=True))
    return out


def by_halves[T](
    read: Callable[[list[str]], Mapping[str, T]], ids: Sequence[str]
) -> tuple[dict[str, T], list[str]]:
    """`read(ids)`, split in halves (down to single leads) while the runner refuses it for size.
    Returns (what was read, the leads whose own read was refused)."""
    ids = list(ids)
    if not ids:
        return {}, []
    try:
        return dict(read(ids)), []
    except BytesCapExceeded:
        if len(ids) == 1:
            return {}, ids
    mid = len(ids) // 2
    first, refused_first = by_halves(read, ids[:mid])
    second, refused_second = by_halves(read, ids[mid:])
    return {**first, **second}, refused_first + refused_second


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

    def proof_keep(self) -> int:
        """Bytes of the day's archive allowance a proof must leave (half of it)."""
        return int(self.runner.cap_bytes() * PROOF_KEEP_SHARE)

    def proofs(self, ids: Iterable[str], day: date) -> dict[str, list[Proof]]:
        """Every snapshot row of the given leads on one day partition, by lead (leads without a
        row are absent). Leaves half of the day's archive allowance."""
        id_list = _ids(ids)
        rows = self.runner.query(
            "archive_proof", self.proof_sql, _params(day, id_list), keep=self.proof_keep()
        )
        out: dict[str, list[Proof]] = {}
        for r in rows:
            out.setdefault(str(r["lead_id"]), []).append(
                Proof(str(r["content_digest"]), str(r["stored_digest"]))
            )
        return out

    def fetch(self, wanted: Mapping[str, str], day: date) -> dict[str, ArchivedRow]:
        """The row each lead's record points to, by (lead id, content digest), on one day
        partition (leads without that row are absent)."""
        id_list = _ids(wanted)
        keys = [f"{lead}:{wanted[lead]}" for lead in id_list]
        rows = self.runner.query("archive_fetch", self.fetch_sql, _params(day, id_list, keys))
        out: dict[str, ArchivedRow] = {}
        for r in sorted(rows, key=lambda r: str(r["snapshot_id"])):  # duplicates of one row: one kept
            row = _row(r)
            if wanted.get(row.lead_id) == row.content_digest:
                out.setdefault(row.lead_id, row)
        return out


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
