"""The real transcript source on BigQuery (design 7.3). Thin on purpose: two parameterised
queries, each dry-run first and capped by `maximum_bytes_billed`.

The BigQuery library is imported only when a client is first needed, so nothing else in the
worker, its tests or CI needs it (install the `bigquery` extra on the worker machine).

The table name comes from settings and is checked against a strict pattern before it is placed
in the SQL text, because BigQuery cannot take a table name as a query parameter. Every value
(time bounds, ids) is a query parameter.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from hub_worker.sources.settings import BigQuerySettings, checked_table
from hub_worker.sources.transcripts import TranscriptKey, TranscriptRow, TranscriptText

# Detect: small columns only, never the text. Partition filter on the source call time with a
# lower bound and no upper bound (B1); the watermark filter with its overlap is applied by the
# caller through @processed_after (B2a).
_DETECT_SQL = """
SELECT call_id, transcript_id, hubspot_id, status, processing_timestamp, hubspot_call_datetime
FROM `{table}`
WHERE hubspot_call_datetime >= @call_window_start
  AND (@processed_after IS NULL OR processing_timestamp > @processed_after)
"""

# Fetch: the text of given transcripts, filtered by the same partition bound, the lead ids (the
# clustering column, so blocks are pruned) and the call ids.
_FETCH_SQL = """
SELECT call_id, transcript_id, hubspot_id, transcript_text
FROM `{table}`
WHERE hubspot_call_datetime >= @call_window_start
  AND hubspot_id IN UNNEST(@hubspot_ids)
  AND call_id IN UNNEST(@call_ids)
  AND transcript_id IN UNNEST(@transcript_ids)
  AND status = 'completed'
"""


class BytesCapExceeded(RuntimeError):
    """The dry run says the query would scan more than the configured cap."""


class BigQueryTranscriptSource:
    def __init__(self, settings: BigQuerySettings, client: Any | None = None) -> None:
        self._settings = settings
        self._table = checked_table(settings.transcript_table)
        self._client = client

    def _bq(self) -> Any:
        if self._client is None:
            from google.cloud import bigquery  # lazy: an optional dependency

            credentials = None
            if self._settings.credentials_path is not None:
                from google.oauth2 import service_account

                # a query is a job, and inserting a job (even a dry run) needs the bigquery scope;
                # the read-only scope is refused with 403. Read-only use is enforced by the key's
                # roles and by the fixed SELECT text here.
                credentials = service_account.Credentials.from_service_account_file(
                    str(self._settings.credentials_path),
                    scopes=["https://www.googleapis.com/auth/bigquery"],
                )
            self._client = bigquery.Client(
                project=self._settings.project, credentials=credentials, location=self._settings.location
            )
        return self._client

    def _run(self, sql: str, params: list[Any]) -> list[Any]:
        from google.cloud import bigquery

        client = self._bq()
        dry = client.query(
            sql,
            job_config=bigquery.QueryJobConfig(query_parameters=params, dry_run=True, use_query_cache=False),
        )
        if (dry.total_bytes_processed or 0) > self._settings.max_bytes_billed:
            raise BytesCapExceeded(
                f"query would scan {dry.total_bytes_processed} bytes, over the cap of "
                f"{self._settings.max_bytes_billed}"
            )
        job = client.query(
            sql,
            job_config=bigquery.QueryJobConfig(
                query_parameters=params, maximum_bytes_billed=self._settings.max_bytes_billed
            ),
        )
        return list(job.result())

    def detect(self, *, call_window_start: datetime, processed_after: datetime | None) -> list[TranscriptRow]:
        from google.cloud import bigquery

        rows = self._run(
            _DETECT_SQL.format(table=self._table),
            [
                bigquery.ScalarQueryParameter("call_window_start", "TIMESTAMP", call_window_start),
                bigquery.ScalarQueryParameter("processed_after", "TIMESTAMP", processed_after),
            ],
        )
        return [
            TranscriptRow(
                call_id=str(r["call_id"]),
                transcript_id=str(r["transcript_id"]),
                hubspot_id=None if r["hubspot_id"] is None else str(r["hubspot_id"]),
                status=r["status"],
                processing_timestamp=r["processing_timestamp"],
                source_call_at=r["hubspot_call_datetime"],
            )
            for r in rows
            if r["call_id"] is not None and r["transcript_id"] is not None
        ]

    def fetch_text(
        self, keys: Sequence[TranscriptKey], *, call_window_start: datetime
    ) -> dict[tuple[str, str], TranscriptText]:
        from google.cloud import bigquery

        if not keys:
            return {}
        wanted = {(k.call_id, k.transcript_id): k for k in keys}
        rows = self._run(
            _FETCH_SQL.format(table=self._table),
            [
                bigquery.ScalarQueryParameter("call_window_start", "TIMESTAMP", call_window_start),
                bigquery.ArrayQueryParameter("hubspot_ids", "STRING", sorted({k.hubspot_id for k in keys})),
                bigquery.ArrayQueryParameter("call_ids", "STRING", sorted({k.call_id for k in keys})),
                bigquery.ArrayQueryParameter(
                    "transcript_ids", "STRING", sorted({k.transcript_id for k in keys})
                ),
            ],
        )
        out: dict[tuple[str, str], TranscriptText] = {}
        for r in rows:
            key = (str(r["call_id"]), str(r["transcript_id"]))
            if key not in wanted or str(r["hubspot_id"]) != wanted[key].hubspot_id:
                continue
            text = r["transcript_text"] or ""
            # several rows per call happen; keep the one with the most text (design 7.1)
            if key not in out or len(text) > len(out[key].text):
                out[key] = TranscriptText(key[0], key[1], wanted[key].hubspot_id, text)
        return out
