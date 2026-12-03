"""The real transcript source on BigQuery (design 7.3). Thin on purpose: two parameterised
queries, run through the guarded runner (`bq_runner.BigQueryRunner`): one read-only SELECT each,
dry-run first, capped by `maximum_bytes_billed` (HUB_BQ_MAX_BYTES_BILLED) and counted.

In the long-running worker the runner counts against the `transcripts` allowance of the day
account (`sources.bq_day`, HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES), shared by the detect poll, the job
runner's text fetches, the nightly sweep and the quality audit. Built without a runner (the
quality gate, a one-shot command) it counts per process against HUB_BQ_TOTAL_MAX_BYTES.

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

from hub_worker.sources.bq_runner import BigQueryRunner, BytesCapExceeded, LazyGoogleClient, Param
from hub_worker.sources.settings import BigQuerySettings, checked_table
from hub_worker.sources.transcripts import TranscriptKey, TranscriptRow, TranscriptText

__all__ = ["BigQueryTranscriptSource", "BytesCapExceeded"]

DETECT = "transcript_detect"
FETCH = "transcript_text"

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


def _detect_params(call_window_start: datetime, processed_after: datetime | None) -> list[Param]:
    return [
        Param("call_window_start", "TIMESTAMP", call_window_start),
        Param("processed_after", "TIMESTAMP", processed_after),
    ]


class BigQueryTranscriptSource:
    """`TranscriptSource` over BigQuery. `runner`: the guarded runner to use (the long-running
    worker passes one on its day account); without it one is built that counts per process.
    `client`: a `bq_runner.BigQueryClient` for that built runner (tests pass a fake)."""

    def __init__(
        self, settings: BigQuerySettings, client: Any | None = None, *, runner: BigQueryRunner | None = None
    ) -> None:
        self._settings = settings
        self._table = checked_table(settings.transcript_table)
        if runner is None:
            if client is None:
                client = LazyGoogleClient(settings.project, settings.credentials_path, settings.location)
            runner = BigQueryRunner(
                client,
                settings.location,
                settings.max_bytes_billed,
                settings.max_bytes_total,
                keep_stats=False,
            )
        self.runner = runner

    def detect(self, *, call_window_start: datetime, processed_after: datetime | None) -> list[TranscriptRow]:
        rows = self.runner.query(
            DETECT, _DETECT_SQL.format(table=self._table), _detect_params(call_window_start, processed_after)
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

    def detect_dry_run(self, *, call_window_start: datetime, processed_after: datetime | None) -> int:
        """The bytes one detect query would scan, from a dry run: nothing is read or billed. The
        partition bound decides the bytes; `processed_after` prunes nothing."""
        return self.runner.dry_run(
            DETECT, _DETECT_SQL.format(table=self._table), _detect_params(call_window_start, processed_after)
        )

    def fetch_text(
        self, keys: Sequence[TranscriptKey], *, call_window_start: datetime
    ) -> dict[tuple[str, str], TranscriptText]:
        if not keys:
            return {}
        wanted = {(k.call_id, k.transcript_id): k for k in keys}
        rows = self.runner.query(
            FETCH,
            _FETCH_SQL.format(table=self._table),
            [
                Param("call_window_start", "TIMESTAMP", call_window_start),
                Param("hubspot_ids", "STRING", sorted({k.hubspot_id for k in keys}), array=True),
                Param("call_ids", "STRING", sorted({k.call_id for k in keys}), array=True),
                Param("transcript_ids", "STRING", sorted({k.transcript_id for k in keys}), array=True),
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
