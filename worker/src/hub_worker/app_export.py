"""The nightly export of the app-owned tables to the BigQuery results dataset (design 5.4).

NOT RUN YET. This step needs write access to a results dataset, which no account of this project
has today. It is built against a fake client (tests) and has never written to BigQuery.

Six tables (leadership_allowlist, owner_alias manual rows, promise_mark, program_fact,
playbook_snippet, erasure_suppression), each night, each on its own:
  1. reads every row through `worker.export_rows(table)` (fixed columns per table, migration
     20261204000800) into a local spool file, in one database transaction that ends before
     anything is sent;
  2. replaces the configured destination table with those rows (a load job with
     WRITE_TRUNCATE: a full replace per table per night);
  3. copies it to a date-stamped table `<destination>_YYYYMMDD` (IST day);
  4. deletes this table's date-stamped copies older than `HUB_EXPORT_KEEP_DAYS` (default 7).

The access log is append-only, because the database keeps it `HUB_ACCESS_LOG_KEEP_DAYS` (90 by
default; with this export off, older rows are gone for good) and BigQuery keeps it
longer (design 9, 10.5): each night it sends only the rows with an id above the last id it sent
(kept in `sync_state`, lane housekeeping, source export_access_log), through
`worker.export_access_log(after_id, limit)`, in batches of at most `LOG_BATCH_ROWS` in id order,
appending each batch to the destination (never truncating it) and moving the kept id after each
batch BigQuery accepted. It has no dated copies and is never pruned; neither the full-replace
path nor the pruning can name it (`_allowed`). Rows the database pruned before they were sent
leave a gap in the ids, which is not an error.
Delivery is at least once: a crash between a load that succeeded and the write of the kept id
sends that batch again the next night. Duplicates carry the same `id` and can be removed by it.

A table that fails is logged and the others still run; the step then fails.

Where it writes comes only from the private sources file: an `exports` object in `sources.json`
naming the destination `project.dataset.table` of each of the seven tables (all seven, nothing
else; invented names in `worker/private.example/sources.json`). Without it the step is off. A
destination may not end in `_` and eight digits, nor look like another destination's dated
copy, so one table's pruning can never match another destination.

This module is separate from `sources.bq_runner`, the guard that keeps every query read-only, on
purpose: that guard stays read-only, and this module runs no query text at all (load, copy, list
and delete jobs only).

Personal data in the exported rows: emails (leadership_allowlist email and added_by; approved_by
and requested_by where an email was recorded), user ids (promise_mark.marked_by,
access_log.user_id), people's names (owner_alias.alias), lead ids (promise_mark,
erasure_suppression, access_log) and the filters of logged calls (access_log.filters). The design
asks for these tables whole; the results dataset must be as closed as the source data.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import IO, Any, Protocol

import psycopg

from hub_worker.config import ConfigError, _int
from hub_worker.db import bookkeeping
from hub_worker.db.connection import Timeouts, transaction
from hub_worker.logs import get_logger
from hub_worker.private_content import PrivateContentError, PrivateDir
from hub_worker.sources.settings import _TABLE_RE
from hub_worker.workdays import IST

log = get_logger(__name__)

SOURCES_FILE = "sources.json"
COPY_SUFFIX = re.compile(r"_(\d{8})")
DATED_END = re.compile(r"_\d{8}$")
APPEND_TABLE = "access_log"  # append-only, in increments of id; no dated copies, never pruned
LOG_BATCH_ROWS = 50_000  # access-log rows per batch; a long gap goes in several batches
LOG_STATE_LANE, LOG_STATE_SOURCE = "housekeeping", "export_access_log"  # where the last id sent is kept


@dataclass(frozen=True)
class Column:
    name: str
    type: str  # BigQuery type: STRING, INT64, BOOL, TIMESTAMP
    repeated: bool = False


def _cols(*spec: str) -> tuple[Column, ...]:
    out = []
    for s in spec:
        name, kind = s.split(":")
        out.append(Column(name, kind.rstrip("[]"), kind.endswith("[]")))
    return tuple(out)


# The columns `worker.export_rows` returns for each table, in order; jsonb columns are JSON text.
TABLES: Mapping[str, tuple[Column, ...]] = {
    "leadership_allowlist": _cols("email:STRING", "added_by:STRING", "added_at:TIMESTAMP", "note:STRING"),
    "owner_alias": _cols("alias:STRING", "person_id:INT64", "source:STRING", "updated_at:TIMESTAMP"),
    "promise_mark": _cols("lead_id:STRING", "promise_key:STRING", "marked_by:STRING", "marked_at:TIMESTAMP",
                          "mark:STRING"),
    "program_fact": _cols("fact_id:INT64", "topic:STRING", "text:STRING", "value:STRING",
                          "valid_from:TIMESTAMP", "valid_to:TIMESTAMP", "approved_by:STRING",
                          "approved_at:TIMESTAMP", "version:INT64"),
    "playbook_snippet": _cols("snippet_id:INT64", "pid:STRING", "trigger_kind:STRING", "trigger_code:STRING",
                              "text:STRING", "fact_ids:INT64[]", "evidence_exchange_ids:STRING[]",
                              "evidence_n:INT64", "evidence_enrolled:INT64", "approved_by:STRING",
                              "approved_at:TIMESTAMP", "version:INT64", "active:BOOL"),
    "erasure_suppression": _cols("lead_id:STRING", "requested_at:TIMESTAMP", "requested_by:STRING"),
    "access_log": _cols("id:INT64", "user_id:STRING", "app_role:STRING", "action:STRING", "lead_id:STRING",
                        "filters:STRING", "rows_returned:INT64", "at:TIMESTAMP"),
}  # fmt: skip
FULL_TABLES = tuple(t for t in TABLES if t != APPEND_TABLE)  # full replace with dated copies


def _err(msg: str) -> PrivateContentError:
    return PrivateContentError(f"{SOURCES_FILE}: {msg}")


@dataclass(frozen=True)
class ExportConfig:
    """Destination `project.dataset.table` per exported table, and how many days of date-stamped
    copies to keep."""

    tables: Mapping[str, str]
    keep_days: int = 7

    @classmethod
    def from_dict(cls, data: Any, keep_days: int = 7) -> ExportConfig:
        if not isinstance(data, dict) or not isinstance(data.get("tables"), dict):
            raise _err("exports must be an object with a tables object")
        given = {k: v for k, v in data["tables"].items() if not str(k).startswith("_")}
        if set(given) != set(TABLES):
            raise _err(f"exports.tables must name exactly these tables: {', '.join(TABLES)}")
        for key, name in given.items():
            if not isinstance(name, str) or not _TABLE_RE.fullmatch(name):
                raise _err(f"exports.tables.{key} must be project.dataset.table (letters, digits, - and _)")
        if len(set(given.values())) != len(given):
            raise _err("exports.tables must name a different destination for each table")
        # the pruning of one table's dated copies must never match another configured destination
        for key, name in given.items():
            for other_key, other in given.items():
                rest = name[len(other):]
                if other_key != key and name.startswith(other) and COPY_SUFFIX.fullmatch(rest):
                    raise _err(f"exports.tables.{key} looks like a dated copy of exports.tables.{other_key}")
            if DATED_END.search(name.rsplit(".", 1)[1]):
                raise _err(f"exports.tables.{key} must not end in _ and eight digits (a dated copy's form)")
        return cls({k: given[k] for k in TABLES}, keep_days)


def load_export_config(private_dir: Path, env: Mapping[str, str] | None = None) -> ExportConfig | None:
    """The export destinations, or None when `sources.json` is missing or has no `exports` (the
    step is then off). A present but wrong `exports` raises."""
    env = os.environ if env is None else env
    if not (private_dir / SOURCES_FILE).is_file():
        return None
    data = PrivateDir(private_dir).json(SOURCES_FILE)
    if data.get("exports") is None:
        return None
    keep = _int(env, "HUB_EXPORT_KEEP_DAYS", 7, 1, 366)
    return ExportConfig.from_dict(data["exports"], keep)


class ExportClient(Protocol):
    """What the export needs from BigQuery. No query text is ever sent."""

    def replace_table(self, table: str, columns: Sequence[Column], ndjson: IO[bytes]) -> None:
        """Load newline-delimited JSON into `table`, replacing its rows and schema."""
        ...

    def append_rows(self, table: str, columns: Sequence[Column], ndjson: IO[bytes]) -> None:
        """Load newline-delimited JSON into `table`, adding to its rows (creating it if needed);
        never truncates."""
        ...

    def copy_table(self, source: str, destination: str) -> None:
        """Copy `source` over `destination` (replacing it)."""
        ...

    def list_tables(self, dataset: str) -> list[str]:
        """Table ids (without project and dataset) in `project.dataset`."""
        ...

    def delete_table(self, table: str) -> None: ...


class ExportRefused(RuntimeError):
    """A destination outside the configured tables and their date-stamped copies."""


@dataclass
class ExportReport:
    as_of: date | None = None
    rows: dict[str, int] = field(default_factory=dict)
    copies_deleted: int = 0
    failed: list[str] = field(default_factory=list)
    access_log_batches: int = 0
    access_log_last_id: int | None = None


class AppTableExport:
    def __init__(
        self,
        config: ExportConfig,
        client: ExportClient,
        *,
        spool_bytes: int = 8 << 20,
        log_batch_rows: int = LOG_BATCH_ROWS,
    ) -> None:
        if not 1 <= log_batch_rows <= 100_000:
            raise ValueError("log_batch_rows must be 1 to 100000")
        self.config = config
        self.client = client
        self.spool_bytes = spool_bytes
        self.log_batch_rows = log_batch_rows

    # ------------------------------------------------------------ the allowlist
    @staticmethod
    def _is_or_copy_of(name: str, dest: str) -> bool:
        return name == dest or (name.startswith(dest) and COPY_SUFFIX.fullmatch(name[len(dest):]) is not None)

    def _allowed(self, name: str) -> str:
        """A full-replace table's destination or one of its own dated copies; never the
        append-only access log, whatever the name."""
        if self._is_or_copy_of(name, self.config.tables[APPEND_TABLE]):
            raise ExportRefused("the append-only access log cannot be replaced, copied over or deleted")
        for table in FULL_TABLES:
            if self._is_or_copy_of(name, self.config.tables[table]):
                return name
        raise ExportRefused("an export destination outside the configured tables was refused")

    def _allowed_append(self, name: str) -> str:
        """Only the access log's own destination may be appended to."""
        if name != self.config.tables[APPEND_TABLE]:
            raise ExportRefused("only the access log's destination may be appended to")
        return name

    @staticmethod
    def copy_name(dest: str, day: date) -> str:
        return f"{dest}_{day:%Y%m%d}"

    # ------------------------------------------------------------ reading rows
    def _spool(
        self, conn: psycopg.Connection, table: str, sql: str, params: Sequence[Any], timeouts: Timeouts
    ) -> tuple[IO[bytes], int, int | None]:
        """(spool of NDJSON rows, row count, the highest `id` when the rows have one)."""
        names = [c.name for c in TABLES[table]]
        spool: IO[bytes] = tempfile.SpooledTemporaryFile(max_size=self.spool_bytes)  # noqa: SIM115
        n, top = 0, None
        try:
            with transaction(conn, timeouts), conn.cursor(name=f"export_{table}") as cur:
                cur.itersize = 2000
                cur.execute(sql, list(params))
                for (row,) in cur:
                    if set(row) != set(names):
                        raise RuntimeError(f"export of {table}: the database returned other columns")
                    spool.write(json.dumps({k: row[k] for k in names}, separators=(",", ":")).encode("utf-8"))
                    spool.write(b"\n")
                    n += 1
                    if "id" in row:
                        top = int(row["id"]) if top is None else max(top, int(row["id"]))
            spool.seek(0)
        except BaseException:
            spool.close()
            raise
        return spool, n, top

    # ------------------------------------------------------------ the six full-replace tables
    def export_table(self, conn: psycopg.Connection, table: str, day: date, timeouts: Timeouts) -> int:
        if table not in FULL_TABLES:
            raise ExportRefused(f"{table} is not a full-replace table")
        dest = self._allowed(self.config.tables[table])
        spool, n, _ = self._spool(conn, table, "select r from worker.export_rows(%s) as r", [table], timeouts)
        with spool:
            self.client.replace_table(dest, TABLES[table], spool)
        self.client.copy_table(dest, self._allowed(self.copy_name(dest, day)))
        return n

    def prune_copies(self, table: str, day: date) -> int:
        if table not in FULL_TABLES:
            return 0  # the access log has no dated copies
        dest = self.config.tables[table]
        project_dataset, base = dest.rsplit(".", 1)
        oldest_kept = day - timedelta(days=self.config.keep_days - 1)
        deleted = 0
        for name in self.client.list_tables(project_dataset):
            m = COPY_SUFFIX.fullmatch(name[len(base):]) if name.startswith(base) else None
            if m is None:
                continue
            try:
                stamped = datetime.strptime(m.group(1), "%Y%m%d").date()
            except ValueError:
                continue
            if stamped < oldest_kept:
                self.client.delete_table(self._allowed(f"{project_dataset}.{name}"))
                deleted += 1
        return deleted

    # ------------------------------------------------------------ the append-only access log
    @staticmethod
    def last_sent_id(conn: psycopg.Connection) -> int:
        with transaction(conn):
            state = bookkeeping.get_state(conn, LOG_STATE_LANE, LOG_STATE_SOURCE)
        value = state.detail.get("last_id")
        return int(value) if isinstance(value, int) and value >= 0 else 0

    def export_access_log(self, conn: psycopg.Connection, timeouts: Timeouts, report: ExportReport) -> int:
        """Append the access-log rows after the last id sent, in batches, moving the kept id after
        each batch the client accepted. Returns the rows sent."""
        dest = self._allowed_append(self.config.tables[APPEND_TABLE])
        after = self.last_sent_id(conn)
        report.access_log_last_id = after
        sent = 0
        while True:
            spool, n, top = self._spool(
                conn, APPEND_TABLE, "select r from worker.export_access_log(%s, %s) as r",
                [after, self.log_batch_rows], timeouts,
            )  # fmt: skip
            with spool:
                if n == 0:
                    break
                self.client.append_rows(dest, TABLES[APPEND_TABLE], spool)
            # a crash between the load above and this write sends the batch again next night
            assert top is not None
            with transaction(conn):
                now = conn.execute("select pg_catalog.now()").fetchone()[0]  # type: ignore[index]
                bookkeeping.put_state(
                    conn, LOG_STATE_LANE, LOG_STATE_SOURCE, watermark=now,
                    detail={"last_id": top, "batch_rows": n, "sent_at": now.isoformat()},
                )  # fmt: skip
            after, sent = top, sent + n
            report.access_log_last_id = top
            report.access_log_batches += 1
            if n < self.log_batch_rows:
                break
        return sent

    # ------------------------------------------------------------ the step
    def run(
        self,
        connect: Callable[[], psycopg.Connection],
        timeouts: Timeouts,
        *,
        today: date | None = None,
    ) -> ExportReport:
        day = today or datetime.now(IST).date()
        report = ExportReport(as_of=day)
        for table in FULL_TABLES:
            try:
                with connect() as conn:
                    report.rows[table] = self.export_table(conn, table, day, timeouts)
                report.copies_deleted += self.prune_copies(table, day)
            except Exception:
                report.failed.append(table)
                log.error("export: table %s failed; the other tables still run", table, exc_info=True)
        try:
            with connect() as conn:
                report.rows[APPEND_TABLE] = self.export_access_log(conn, timeouts, report)
        except Exception:
            report.failed.append(APPEND_TABLE)
            log.error("export: the access log failed; batches sent before it stay sent", exc_info=True)
        log.info(
            "export: %d tables, %d rows, %d old copies deleted, access log up to id %s, failed: %s",
            len(report.rows), sum(report.rows.values()), report.copies_deleted, report.access_log_last_id,
            ",".join(report.failed) or "none",
        )  # fmt: skip
        return report

# ---------------------------------------------------------------------------------------------
# The adapter to the real library (imported only when the step first writes). Never run yet.
# ---------------------------------------------------------------------------------------------

BQ_SCOPE = "https://www.googleapis.com/auth/bigquery"


class GoogleExportClient:
    """`ExportClient` over google-cloud-bigquery, created on first use. The key (if any) must be
    one whose roles may write the results dataset and nothing else; it is not the read-only key
    of the sources."""

    def __init__(self, project: str, credentials_path: Path | None, location: str) -> None:
        self._args = (project, credentials_path, location)
        self._client: Any = None

    def _get(self) -> Any:
        if self._client is None:
            from google.cloud import bigquery

            project, credentials_path, location = self._args
            credentials = None
            if credentials_path is not None:
                from google.oauth2 import service_account

                credentials = service_account.Credentials.from_service_account_file(
                    str(credentials_path), scopes=[BQ_SCOPE]
                )
            self._client = bigquery.Client(project=project, credentials=credentials, location=location)
        return self._client

    def replace_table(self, table: str, columns: Sequence[Column], ndjson: IO[bytes]) -> None:
        from google.cloud import bigquery

        config = bigquery.LoadJobConfig(
            source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
            schema=[bigquery.SchemaField(c.name, c.type, mode="REPEATED" if c.repeated else "NULLABLE")
                    for c in columns],
        )  # fmt: skip
        self._get().load_table_from_file(ndjson, table, job_config=config).result()

    def append_rows(self, table: str, columns: Sequence[Column], ndjson: IO[bytes]) -> None:
        from google.cloud import bigquery

        config = bigquery.LoadJobConfig(
            source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
            create_disposition=bigquery.CreateDisposition.CREATE_IF_NEEDED,
            schema=[bigquery.SchemaField(c.name, c.type, mode="REPEATED" if c.repeated else "NULLABLE")
                    for c in columns],
        )  # fmt: skip
        self._get().load_table_from_file(ndjson, table, job_config=config).result()

    def copy_table(self, source: str, destination: str) -> None:
        from google.cloud import bigquery

        config = bigquery.CopyJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE)
        self._get().copy_table(source, destination, job_config=config).result()

    def list_tables(self, dataset: str) -> list[str]:
        return [t.table_id for t in self._get().list_tables(dataset)]

    def delete_table(self, table: str) -> None:
        self._get().delete_table(table, not_found_ok=True)


def build_export(private_dir: Path, env: Mapping[str, str] | None = None) -> AppTableExport | None:
    """The export step's object when `sources.json` names the destinations, else None. Uses
    HUB_BQ_PROJECT, HUB_BQ_LOCATION and HUB_BQ_EXPORT_CREDENTIALS (a key file that may write the
    results dataset; host default credentials when unset)."""
    from hub_worker.sources.settings import load_bq_connection

    env = os.environ if env is None else env
    config = load_export_config(private_dir, env)
    if config is None:
        return None
    conn = load_bq_connection(env)
    raw = (env.get("HUB_BQ_EXPORT_CREDENTIALS") or "").strip()
    creds = Path(raw).expanduser() if raw else None
    if creds is not None and not creds.is_file():
        raise ConfigError("HUB_BQ_EXPORT_CREDENTIALS must name an existing service-account key file")
    return AppTableExport(config, GoogleExportClient(conn.project, creds, conn.location))
