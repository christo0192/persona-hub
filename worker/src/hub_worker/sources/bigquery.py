"""The real transcript source on BigQuery (design 7.3). Thin on purpose: two parameterised
queries, run through the guarded runner (`bq_runner.BigQueryRunner`): one read-only SELECT each,
dry-run first, capped by `maximum_bytes_billed` (HUB_BQ_MAX_BYTES_BILLED) and counted.

In the long-running worker the runner counts against the `transcripts` allowance of the day
account (`sources.bq_day`, HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES), shared by the detect poll, the job
runner's text fetches, the nightly sweep and the quality audit. Every text fetch must leave the
poll reserve (HUB_BQ_POLL_RESERVE_BYTES) of it for the polls and the sweep. Built without a
runner (the quality gate, a one-shot command) it counts per process against
HUB_BQ_TOTAL_MAX_BYTES (no reserve then: no poll runs in that process).

A text fetch scans the text column between two partition bounds taken from its keys' own source
call times. `fetch_text_ahead` is the same query for more keys (the job runner's fetch-ahead),
run only when its dry run fits; it never marks the allowance spent.

The BigQuery library is imported only when a client is first needed, so nothing else in the
worker, its tests or CI needs it (install the `bigquery` extra on the worker machine).

The table name comes from settings and is checked against a strict pattern before it is placed
in the SQL text, because BigQuery cannot take a table name as a query parameter. Every value
(time bounds, ids) is a query parameter.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from hub_worker.captions.ids import caption_id, is_caption_id
from hub_worker.sources.bq_runner import (
    BigQueryRunner,
    BytesCapExceeded,
    LazyGoogleClient,
    Param,
    TotalBytesCapExceeded,
)
from hub_worker.sources.settings import BigQuerySettings, checked_table
from hub_worker.sources.transcripts import (
    AheadFetch,
    TranscriptKey,
    TranscriptRow,
    TranscriptText,
    fetch_window_end,
)

__all__ = ["BigQueryTranscriptSource", "BytesCapExceeded"]

DETECT = "transcript_detect"
FETCH = "transcript_text"
FETCH_AHEAD = "transcript_text_ahead"

# Detect: small columns only, never the text. Partition filter on the source call time with a
# lower bound and no upper bound (B1); the watermark filter with its overlap is applied by the
# caller through @processed_after (B2a).
_DETECT_SQL = """
SELECT call_id, transcript_id, hubspot_id, status, processing_timestamp, hubspot_call_datetime
FROM `{table}`
WHERE hubspot_call_datetime >= @call_window_start
  AND (@processed_after IS NULL OR processing_timestamp > @processed_after)
"""

# Fetch: the text of given transcripts, filtered by both partition bounds (the keys' own source
# call times, earliest minus a margin to latest plus the margin: `transcripts.fetch_window`), the
# lead ids (the clustering column, so blocks are pruned) and the call ids. Without the upper bound
# the scan ran from the earliest key up to now.
_FETCH_SQL = """
SELECT call_id, transcript_id, hubspot_id, transcript_text
FROM `{table}`
WHERE hubspot_call_datetime >= @call_window_start
  AND hubspot_call_datetime < @call_window_end
  AND hubspot_id IN UNNEST(@hubspot_ids)
  AND call_id IN UNNEST(@call_ids)
  AND transcript_id IN UNNEST(@transcript_ids)
  AND status = 'completed'
"""

# Only for a caller that gives no upper bound for keys that cannot carry one (a key of the quality
# tools without its source call time): the lower bound alone, as before.
_FETCH_OPEN_SQL = """
SELECT call_id, transcript_id, hubspot_id, transcript_text
FROM `{table}`
WHERE hubspot_call_datetime >= @call_window_start
  AND hubspot_id IN UNNEST(@hubspot_ids)
  AND call_id IN UNNEST(@call_ids)
  AND transcript_id IN UNNEST(@transcript_ids)
  AND status = 'completed'
"""


# Fetch with caption keys (rows without a transcript id, `hub_worker.captions`): the same bounds and
# filters, the real ids as before, and the rows without an id of the caption keys' calls. Used only
# when at least one key is a caption key; otherwise the SQL above is sent unchanged.
_FETCH_CAPTIONS_SQL = """
SELECT call_id, transcript_id, hubspot_id, transcript_text
FROM `{table}`
WHERE hubspot_call_datetime >= @call_window_start
  AND hubspot_call_datetime < @call_window_end
  AND hubspot_id IN UNNEST(@hubspot_ids)
  AND call_id IN UNNEST(@call_ids)
  AND status = 'completed'
  AND (transcript_id IN UNNEST(@transcript_ids)
       OR (transcript_id IS NULL AND call_id IN UNNEST(@caption_call_ids)))
"""

_FETCH_CAPTIONS_OPEN_SQL = """
SELECT call_id, transcript_id, hubspot_id, transcript_text
FROM `{table}`
WHERE hubspot_call_datetime >= @call_window_start
  AND hubspot_id IN UNNEST(@hubspot_ids)
  AND call_id IN UNNEST(@call_ids)
  AND status = 'completed'
  AND (transcript_id IN UNNEST(@transcript_ids)
       OR (transcript_id IS NULL AND call_id IN UNNEST(@caption_call_ids)))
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
        self,
        settings: BigQuerySettings,
        client: Any | None = None,
        *,
        runner: BigQueryRunner | None = None,
        captions_mode: str = "off",
    ) -> None:
        self._settings = settings
        self._table = checked_table(settings.transcript_table)
        # HUB_CAPTIONS_MODE (hub_worker.captions): off drops the rows without a transcript id (and
        # counts them); dry_run and on give a completed one its synthetic id
        self.captions_mode = captions_mode
        self.last_detect_counts: dict[str, int] = {}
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
        out, self.last_detect_counts = detect_rows(
            (
                (
                    None if r["call_id"] is None else str(r["call_id"]),
                    None if r["transcript_id"] is None else str(r["transcript_id"]),
                    None if r["hubspot_id"] is None else str(r["hubspot_id"]),
                    r["status"],
                    r["processing_timestamp"],
                    r["hubspot_call_datetime"],
                )
                for r in rows
            ),
            self.captions_mode,
        )
        return out

    def detect_dry_run(self, *, call_window_start: datetime, processed_after: datetime | None) -> int:
        """The bytes one detect query would scan, from a dry run: nothing is read or billed. The
        partition bound decides the bytes; `processed_after` prunes nothing."""
        return self.runner.dry_run(
            DETECT, _DETECT_SQL.format(table=self._table), _detect_params(call_window_start, processed_after)
        )

    @property
    def poll_reserve_bytes(self) -> int:
        """Bytes of the day's transcripts allowance a text fetch must leave (polls may use them)."""
        return self._settings.poll_reserve_bytes

    def _fetch_query(
        self, keys: Sequence[TranscriptKey], call_window_start: datetime, call_window_end: datetime | None
    ) -> tuple[str, list[Param]]:
        """The text query and its parameters. Without `call_window_end` the bound is taken from
        the keys (latest source call time plus the margin) when every key carries its source call
        time; only otherwise does the query keep the lower bound alone."""
        if call_window_end is None and all(k.source_call_at is not None for k in keys):
            call_window_end = fetch_window_end(keys)
        params = [Param("call_window_start", "TIMESTAMP", call_window_start)]
        if call_window_end is not None:
            params.append(Param("call_window_end", "TIMESTAMP", call_window_end))
        captions = sorted({k.call_id for k in keys if is_caption_id(k.transcript_id)})
        params += [
            Param("hubspot_ids", "STRING", sorted({k.hubspot_id for k in keys}), array=True),
            Param("call_ids", "STRING", sorted({k.call_id for k in keys}), array=True),
            Param(
                "transcript_ids",
                "STRING",
                sorted({k.transcript_id for k in keys if not is_caption_id(k.transcript_id)}),
                array=True,
            ),
        ]
        if not captions:
            sql = _FETCH_SQL if call_window_end is not None else _FETCH_OPEN_SQL
            return sql.format(table=self._table), params
        params.append(Param("caption_call_ids", "STRING", captions, array=True))
        sql = _FETCH_CAPTIONS_SQL if call_window_end is not None else _FETCH_CAPTIONS_OPEN_SQL
        return sql.format(table=self._table), params

    def fetch_text(
        self,
        keys: Sequence[TranscriptKey],
        *,
        call_window_start: datetime,
        call_window_end: datetime | None = None,
        timeout_s: float | None = None,
    ) -> dict[tuple[str, str], TranscriptText]:
        """The texts of `keys` in one query. With the day account it must leave the poll reserve
        (`PollReserveRefusal` otherwise). `timeout_s`: how long the dry run and the query may take
        (the lead chat's fills; None: the client's own)."""
        if not keys:
            return {}
        sql, params = self._fetch_query(keys, call_window_start, call_window_end)
        rows = self.runner.query_counted(
            FETCH, sql, params, keep=self.poll_reserve_bytes, timeout_s=timeout_s
        )[0]
        return _texts(keys, rows)

    def probe_text(
        self, keys: Sequence[TranscriptKey], *, call_window_start: datetime, call_window_end: datetime,
        timeout_s: float | None = None,
    ) -> int:  # fmt: skip
        """The bytes one text query of `keys` would scan, from its dry run, with every check
        before it (the day account readable, the allowance not spent) and the per-query cap
        (`BytesCapExceeded`). Nothing is read, billed or held, and the allowance is never marked
        spent by it. The lead chat's transcript fill uses it to fit its query under its cap."""
        sql, params = self._fetch_query(keys, call_window_start, call_window_end)
        return self.runner.probe(FETCH, sql, params, keep=self.poll_reserve_bytes, timeout_s=timeout_s)

    def fetch_text_ahead(
        self, keys: Sequence[TranscriptKey], *, call_window_start: datetime, call_window_end: datetime
    ) -> AheadFetch | None:
        """The texts of `keys` (a batch's and those of the jobs after it) in one query, run only
        when its dry run fits under the per-query cap and in what the day's allowance has left
        above the poll reserve. None, with nothing run (and, with a poll reserve set, the
        allowance not marked spent), when it does not, or when another read took the room between
        the dry run and the query: the caller then runs the batch-only query, which follows the
        ordinary rules."""
        if not keys:
            return AheadFetch({}, 0, 0)
        keep = self.poll_reserve_bytes
        sql, params = self._fetch_query(keys, call_window_start, call_window_end)
        try:
            dry = self.runner.probe(FETCH_AHEAD, sql, params, keep=keep)
            if dry > self.runner.room(keep=keep):
                return None
            rows, dry, used = self.runner.query_counted(FETCH_AHEAD, sql, params, keep=keep)
        except (BytesCapExceeded, TotalBytesCapExceeded):
            return None
        return AheadFetch(_texts(keys, rows), dry, used)


def detect_rows(
    rows: Iterable[tuple[str | None, str | None, str | None, str | None, datetime | None, datetime | None]],
    mode: str,
) -> tuple[list[TranscriptRow], dict[str, int]]:
    """Detected rows as `TranscriptRow`s, and the counts of the rows without a transcript id.

    (call id, transcript id, lead id, status, processing time, source call time) each. A row
    without a call id is dropped. A row without a transcript id is counted: `no_id_completed`
    (status completed) or `no_id_other`; with `mode` dry_run or on a completed one gets its caption
    id (`hub_worker.captions.ids.caption_id`), every other one is dropped (recording it could mark
    a call as having no transcript). A real id with the reserved caption prefix is refused and
    counted (`reserved_prefix`)."""
    out: list[TranscriptRow] = []
    counts = {"no_id_completed": 0, "no_id_other": 0, "reserved_prefix": 0}
    for call_id, transcript_id, hubspot_id, status, processed, call_at in rows:
        if call_id is None:
            continue
        if transcript_id is None:
            if status != "completed":
                counts["no_id_other"] += 1
                continue
            counts["no_id_completed"] += 1
            if mode not in ("dry_run", "on"):
                continue
            transcript_id = caption_id(call_id, processed)
        elif is_caption_id(transcript_id):
            counts["reserved_prefix"] += 1
            continue
        out.append(TranscriptRow(call_id, transcript_id, hubspot_id, status, processed, call_at))
    return out, counts


def _texts(
    keys: Sequence[TranscriptKey], rows: Sequence[dict[str, Any]]
) -> dict[tuple[str, str], TranscriptText]:
    """The rows that match a key exactly (call id, transcript id and lead id), one per call. A row
    without a transcript id is offered to every caption key of its call with the same lead id."""
    wanted = {(k.call_id, k.transcript_id): k for k in keys}
    captions: dict[str, list[TranscriptKey]] = {}
    for k in keys:
        if is_caption_id(k.transcript_id):
            captions.setdefault(k.call_id, []).append(k)
    out: dict[tuple[str, str], TranscriptText] = {}
    for r in rows:
        text = r["transcript_text"] or ""
        if r["transcript_id"] is None:
            matches = [
                k for k in captions.get(str(r["call_id"]), ()) if k.hubspot_id == str(r["hubspot_id"])
            ]
        else:
            key = (str(r["call_id"]), str(r["transcript_id"]))
            k = wanted.get(key)
            matches = [] if k is None or is_caption_id(k.transcript_id) else [k]
            if k is not None and str(r["hubspot_id"]) != k.hubspot_id:
                matches = []
        for k in matches:
            key = (k.call_id, k.transcript_id)
            # several rows per call happen; keep the one with the most text (design 7.1)
            if key not in out or len(text) > len(out[key].text):
                out[key] = TranscriptText(key[0], key[1], k.hubspot_id, text)
    return out
