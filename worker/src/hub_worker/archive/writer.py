"""Writing to the warehouse archive: load jobs only, never query text.

The nightly mirror appends newline-delimited JSON to the snapshot table and to the erased-ids
table with load jobs (WRITE_APPEND, CREATE_NEVER, the schema from `archive.schema`, no bad row
allowed). Before the first load of a night it reads both tables' definitions once (`ready`): a
missing table, or one whose columns do not hold this code's schema, stops the mirror with a
clear message and nothing is sent. A load job that fails, or reports any row error, raises:
nothing of that chunk is marked in the database, and the next night sends it again.

`python -m hub_worker --archive-init` (`init_archive`) creates the two tables and the view from
the same definition when they do not exist and the key may create them; it does nothing when they
exist, and when the key may not create them it says the owner must run the template
(docs/archive/lead_analysis_v1.sql.template). It is the only path that creates anything.

The key is HUB_BQ_ARCHIVE_CREDENTIALS: the read key's own file, or a separate key that may only
append to the archive dataset (and run jobs). The read runner's read-only guard is unchanged: it
never sees these jobs.

Every call to the library has a time limit (the upload UPLOAD_TIMEOUT_S, the wait for the job
JOB_TIMEOUT_S, a table read or create REQUEST_TIMEOUT_S), and every library error is turned into
one of this module's errors carrying only the error's class name: no request address, table name
or library text reaches a log line or a traceback (the original is dropped, `from None`). The
library is imported only inside the adapter's methods, never when this module is imported.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Protocol

from hub_worker.archive.config import ArchiveConfig
from hub_worker.archive.schema import (
    CLUSTER_FIELDS,
    ERASED,
    PARTITION_FIELD,
    TABLE,
    TABLE_DESCRIPTION,
    Field,
    bigquery_schema,
    view_sql,
)
from hub_worker.logs import get_logger

log = get_logger(__name__)

TEMPLATE = "docs/archive/lead_analysis_v1.sql.template"
BQ_SCOPE = "https://www.googleapis.com/auth/bigquery"
# legacy type names the API may report, as the definition spells them
_TYPE_ALIASES = {"INTEGER": "INT64", "BOOLEAN": "BOOL", "STRUCT": "RECORD"}


UPLOAD_TIMEOUT_S = 180.0  # sending one load file
JOB_TIMEOUT_S = 300.0  # waiting for one load job to be done
REQUEST_TIMEOUT_S = 60.0  # reading or creating a table


class ArchiveError(RuntimeError):
    """Any failure of the archive writer (its text never holds a name or the library's text)."""


class ArchiveNotReady(ArchiveError):
    """A table is missing or does not hold this code's columns: nothing is sent."""


class ArchiveExpiring(ArchiveNotReady):
    """The snapshot table expires (a table expiration) or drops old partitions (a partition
    expiration): rows a removed lead's restore needs could vanish, so nothing is sent and no
    analysed lead is removed until the owner clears it."""


EXPIRY_FIX = (
    "the owner removes it (ALTER TABLE ... SET OPTIONS (expiration_timestamp = NULL, "
    "partition_expiration_days = NULL)) and checks the dataset's defaults"
)


class ArchiveLoadFailed(ArchiveError):
    """A load job failed, timed out or reported row errors: nothing of its chunk is marked. It
    carries the job's id and the errors' reason codes (never a table name or row text)."""

    def __init__(self, what: str, job_id: str | None = None, reasons: Sequence[str] = ()) -> None:
        self.job_id = job_id
        self.reasons = tuple(sorted(set(reasons)))
        super().__init__(
            f"load job {job_id or 'unknown'} {what}; reasons: {', '.join(self.reasons) or 'none given'}"
        )


def reason_codes(errors: Any) -> list[str]:
    """The `reason` codes of a job's or an exception's error list (short words such as
    `invalid`; the messages, which may quote rows or names, are left out)."""
    out = []
    for e in errors or []:
        reason = e.get("reason") if isinstance(e, dict) else None
        if isinstance(reason, str) and reason.isidentifier() and len(reason) <= 40:
            out.append(reason)
    return out


class ArchiveForbidden(ArchiveError):
    """The key may not do what was asked (HTTP 403)."""


class ArchiveMissing(ArchiveError):
    """The dataset or a table does not exist (HTTP 404)."""


class ArchiveCallFailed(ArchiveError):
    """Another library error (network, time limit, credentials): only its class name is kept."""


def _code(exc: BaseException) -> int | None:
    code = getattr(exc, "code", None)
    return code if isinstance(code, int) else None


@dataclass(frozen=True)
class TableShape:
    """A table's columns as the warehouse reports them: (name, type, mode, inner columns)."""

    name: str
    type: str
    mode: str
    fields: tuple[TableShape, ...] = ()


def missing_columns(have: Sequence[TableShape], want: Sequence[Field], where: str = "") -> list[str]:
    """The columns of `want` the table lacks or holds with another type or mode (a table may have
    more columns than this code writes: the layout only grows)."""
    by_name = {c.name: c for c in have}
    out: list[str] = []
    for f in want:
        got = by_name.get(f.name)
        name = f"{where}{f.name}"
        if got is None:
            out.append(name)
            continue
        kind = _TYPE_ALIASES.get(got.type.upper(), got.type.upper())
        if kind != f.type or (got.mode or "NULLABLE").upper() != f.mode:
            out.append(name)
        elif f.fields:
            out.extend(missing_columns(got.fields, f.fields, name + "."))
    return out


class ArchiveWriter(Protocol):
    """What the mirror and the init command need from the warehouse. No query text is sent."""

    def describe(self, table: str) -> list[TableShape] | None:
        """The table's columns (tables.get), or None when it does not exist."""
        ...

    def expiry(self, table: str) -> str | None:
        """What would make the table lose rows on its own: "table expiration" or "partition
        expiration" (both: joined), or None when neither is set (from the same tables.get)."""
        ...

    def append(self, table: str, fields: Sequence[Field], ndjson: IO[bytes]) -> str:
        """Append newline-delimited JSON to an existing table; returns the load job's id."""
        ...

    def create_table(
        self, table: str, fields: Sequence[Field], *, partition_field: str | None,
        cluster_fields: Sequence[str], description: str,
    ) -> None: ...  # fmt: skip

    def create_view(self, view: str, sql: str) -> None: ...


@dataclass
class ArchiveTables:
    """The mirror's side of the writer: the configured tables only, checked once a night."""

    config: ArchiveConfig
    writer: ArchiveWriter
    _ready: bool = field(default=False, init=False)

    def ready(self) -> None:
        """Read both tables' columns once; raise ArchiveNotReady when one is missing or lacks a
        column this code writes."""
        if self._ready:
            return
        for name, fields, what in (
            (self.config.table, TABLE, "snapshot"),
            (self.config.erased, ERASED, "erased-ids"),
        ):
            shape = self.writer.describe(name)
            if shape is None:
                raise ArchiveNotReady(
                    f"the archive's {what} table does not exist: run python -m hub_worker --archive-init, "
                    f"or the owner creates it from {TEMPLATE}"
                )
            lacking = missing_columns(shape, fields)
            if lacking:
                raise ArchiveNotReady(
                    f"the archive's {what} table lacks {len(lacking)} of this code's columns or holds them "
                    f"with another type ({', '.join(lacking[:5])}); compare it with {TEMPLATE}"
                )
        problem = self.expiry_problem()
        if problem is not None:
            raise ArchiveExpiring(problem)
        self._ready = True

    def expiry_problem(self) -> str | None:
        """One line when the snapshot table has a table or partition expiration, else None."""
        found = self.writer.expiry(self.config.table)
        if not found:
            return None
        return f"the archive's snapshot table has a {found}: rows a restore needs could vanish; {EXPIRY_FIX}"

    def append_snapshots(self, ndjson: IO[bytes]) -> str:
        self.ready()
        return self.writer.append(self.config.table, TABLE, ndjson)

    def append_erased(self, ndjson: IO[bytes]) -> str:
        self.ready()
        return self.writer.append(self.config.erased, ERASED, ndjson)


# ---------------------------------------------------------------------------------------------
# --archive-init
# ---------------------------------------------------------------------------------------------
def init_archive(config: ArchiveConfig, writer: ArchiveWriter, out: Callable[[str], None] = print) -> int:
    """Create what does not exist yet: the snapshot table, the erased-ids table, the view. 0 when
    all three exist afterwards; 1 when the key may not create them or the dataset is missing (a
    message says what the owner does instead). Never prints a name."""
    plan = (
        ("snapshot table", config.table,
         lambda: writer.create_table(config.table, TABLE, partition_field=PARTITION_FIELD,
                                     cluster_fields=CLUSTER_FIELDS, description=TABLE_DESCRIPTION)),
        ("erased-ids table", config.erased,
         lambda: writer.create_table(config.erased, ERASED, partition_field=None, cluster_fields=(),
                                     description="Lead ids erased from the analysis archive")),
        ("latest view", config.latest,
         lambda: writer.create_view(config.latest, view_sql(config.table, config.erased))),
    )  # fmt: skip
    for what, name, create in plan:
        try:
            if writer.describe(name) is not None:
                out(f"archive init: the {what} exists; nothing to do")
                continue
            create()
        except ArchiveForbidden:
            out(f"archive init: the key may not read or create the {what}. The owner creates the tables and "
                f"the view once from {TEMPLATE} (with the names of the private sources file), or gives "
                "this key BigQuery Data Editor on the archive dataset and runs this again.")  # fmt: skip
            return 1
        except ArchiveMissing:
            out("archive init: the archive dataset does not exist. The owner creates it (in the sources' "
                "location) and runs this again.")  # fmt: skip
            return 1
        out(f"archive init: the {what} was created")
    found = writer.expiry(config.table)
    if found:
        out(f"archive init: the snapshot table has a {found}: rows a restore needs could vanish, so the "
            f"mirror and the removal of analysed leads refuse to run; {EXPIRY_FIX}")  # fmt: skip
        return 1
    return 0


# ---------------------------------------------------------------------------------------------
# The adapter to the real library (imported only when first used). Never run against a real
# warehouse by the tests.
# ---------------------------------------------------------------------------------------------
def _shape(fields: Any) -> list[TableShape]:
    return [TableShape(f.name, str(f.field_type), str(f.mode or "NULLABLE"), tuple(_shape(f.fields or ())))
            for f in fields]  # fmt: skip


class GoogleArchiveWriter:
    """`ArchiveWriter` over google-cloud-bigquery, created on first use. Load jobs run in
    `project` (the job project) and `location`."""

    def __init__(self, project: str, credentials_path: Path | None, location: str) -> None:
        self._args = (project, credentials_path, location)
        self._client: Any = None

    def _get(self) -> Any:
        if self._client is None:
            try:
                from google.cloud import bigquery

                project, credentials_path, location = self._args
                credentials = None
                if credentials_path is not None:
                    from google.oauth2 import service_account

                    credentials = service_account.Credentials.from_service_account_file(
                        str(credentials_path), scopes=[BQ_SCOPE]
                    )
                self._client = bigquery.Client(project=project, credentials=credentials, location=location)
            except Exception as exc:
                raise ArchiveCallFailed(
                    f"the archive client could not be made ({type(exc).__name__})"
                ) from None
        return self._client

    @staticmethod
    def _wrap(exc: BaseException, what: str) -> ArchiveError:
        """This module's error for a library error: by HTTP code, else its class name only."""
        if isinstance(exc, ArchiveError):
            return exc
        code = _code(exc)
        if code == 403:
            return ArchiveForbidden(f"{what}: forbidden")
        if code == 404:
            return ArchiveMissing(f"{what}: not found")
        return ArchiveCallFailed(f"{what}: {type(exc).__name__}")

    def _table(self, table: str) -> Any | None:
        try:
            return self._get().get_table(table, timeout=REQUEST_TIMEOUT_S)
        except Exception as exc:
            if _code(exc) == 404:
                return None
            raise self._wrap(exc, "reading a table") from None

    def describe(self, table: str) -> list[TableShape] | None:
        got = self._table(table)
        return None if got is None else _shape(got.schema)

    def expiry(self, table: str) -> str | None:
        got = self._table(table)
        if got is None:
            return None
        found = []
        if getattr(got, "expires", None) is not None:
            found.append("table expiration")
        partitioning = getattr(got, "time_partitioning", None)
        if partitioning is not None and getattr(partitioning, "expiration_ms", None):
            found.append("partition expiration")
        return " and a ".join(found) or None

    def append(self, table: str, fields: Sequence[Field], ndjson: IO[bytes]) -> str:
        try:
            from google.cloud import bigquery

            config = bigquery.LoadJobConfig(
                source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
                write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
                create_disposition=bigquery.CreateDisposition.CREATE_NEVER,
                schema=bigquery_schema(fields),
                max_bad_records=0,
                ignore_unknown_values=False,
            )
            job = self._get().load_table_from_file(ndjson, table, job_config=config, timeout=UPLOAD_TIMEOUT_S)
        except Exception as exc:
            raise self._wrap(exc, "sending a load file") from None
        try:
            job.result(timeout=JOB_TIMEOUT_S)
        except Exception as exc:
            reasons = reason_codes(getattr(job, "errors", None)) or reason_codes(getattr(exc, "errors", None))
            raise ArchiveLoadFailed(
                f"failed or timed out ({type(exc).__name__})",
                str(getattr(job, "job_id", None) or ""),
                reasons,
            ) from None
        if job.errors:
            raise ArchiveLoadFailed(
                f"reported {len(job.errors)} errors", str(job.job_id), reason_codes(job.errors)
            )
        return str(job.job_id)

    def create_table(
        self, table: str, fields: Sequence[Field], *, partition_field: str | None,
        cluster_fields: Sequence[str], description: str,
    ) -> None:  # fmt: skip
        try:
            from google.cloud import bigquery

            t = bigquery.Table(table, schema=bigquery_schema(fields))
            if partition_field is not None:
                t.time_partitioning = bigquery.TimePartitioning(
                    type_=bigquery.TimePartitioningType.DAY, field=partition_field
                )
            if cluster_fields:
                t.clustering_fields = list(cluster_fields)
            t.description = description
            self._get().create_table(t, exists_ok=True, timeout=REQUEST_TIMEOUT_S)
        except Exception as exc:
            raise self._wrap(exc, "creating a table") from None

    def create_view(self, view: str, sql: str) -> None:
        try:
            from google.cloud import bigquery

            t = bigquery.Table(view)
            t.view_query = sql
            self._get().create_table(t, exists_ok=True, timeout=REQUEST_TIMEOUT_S)
        except Exception as exc:
            raise self._wrap(exc, "creating the view") from None
