"""Where transcripts come from (design 7.1, 7.3): the interface the poller and the job runner
use, with no BigQuery in it.

Two operations, matching the two small queries of design 7.3:
- `detect`: small columns only (never the text) for rows whose source call time is at or after
  `call_window_start` (no upper bound: mis-dated rows sit in future partitions) and, when
  `processed_after` is given, whose `processing_timestamp` is after it.
- `fetch_text`: the text of given transcripts, filtered by source call time between
  `call_window_start` and `call_window_end` (exclusive), the call ids and the lead ids, so the
  source can prune by partition and clustering. A key's `source_call_at` is the row's own source
  call time, so `fetch_window` (earliest minus a margin, latest plus the same margin) bounds a
  fetch exactly and loses no row.

A source may also offer `fetch_text_ahead` (the BigQuery source does): the same query for a larger
set of keys, run only when its dry run fits under the per-query cap and in what the day's
allowance has left above the poll reserve; None, with nothing run, otherwise.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

# the margin on both sides of a fetch's window (design 7.3: the partition bound plus one day)
FETCH_MARGIN = timedelta(days=1)


@dataclass(frozen=True)
class TranscriptRow:
    call_id: str
    transcript_id: str
    hubspot_id: str | None
    status: str | None
    processing_timestamp: datetime | None
    # the source's own call time (partition column); unreliable as a call time (design 7.1)
    source_call_at: datetime | None = None


@dataclass(frozen=True)
class TranscriptKey:
    call_id: str
    transcript_id: str
    hubspot_id: str
    source_call_at: datetime | None = None


@dataclass(frozen=True)
class TranscriptText:
    call_id: str
    transcript_id: str
    hubspot_id: str
    text: str = field(repr=False)
    # a caption text the reader would not hand on (hub_worker.captions): a fixed code, and no text
    refused: str | None = None


class TranscriptSource(Protocol):
    def detect(
        self, *, call_window_start: datetime, processed_after: datetime | None
    ) -> list[TranscriptRow]: ...

    def fetch_text(
        self,
        keys: Sequence[TranscriptKey],
        *,
        call_window_start: datetime,
        call_window_end: datetime | None = None,
    ) -> dict[tuple[str, str], TranscriptText]: ...


@dataclass(frozen=True)
class AheadFetch:
    """What one fetch-ahead query returned: the texts found (by call id and transcript id), the
    bytes its dry run said and the bytes counted for it. Counts only besides the texts."""

    texts: Mapping[tuple[str, str], TranscriptText]
    dry_run_bytes: int
    bytes_counted: int


def _source_times(keys: Sequence[TranscriptKey]) -> list[datetime]:
    times = [k.source_call_at for k in keys]
    if not times or any(t is None for t in times):
        raise ValueError("every key needs its source_call_at to bound the fetch")
    return [t for t in times if t is not None]


def fetch_window_start(keys: Sequence[TranscriptKey], *, margin: timedelta = FETCH_MARGIN) -> datetime:
    """The lower partition bound that covers every key: the earliest source call time minus a
    margin. Keys without a recorded source call time cannot be bounded and are refused, so a
    fetch never scans the whole table by accident."""
    return min(_source_times(keys)) - margin


def fetch_window_end(keys: Sequence[TranscriptKey], *, margin: timedelta = FETCH_MARGIN) -> datetime:
    """The upper partition bound (exclusive) that covers every key: the latest source call time
    plus a margin. Keys without a recorded source call time are refused, as for the start."""
    return max(_source_times(keys)) + margin


def fetch_window(
    keys: Sequence[TranscriptKey], *, margin: timedelta = FETCH_MARGIN
) -> tuple[datetime, datetime]:
    """(start, end) of the one window that covers every key: [earliest - margin, latest + margin).
    Keys three weeks apart get one window three weeks (plus two margins) wide."""
    times = _source_times(keys)
    return min(times) - margin, max(times) + margin
