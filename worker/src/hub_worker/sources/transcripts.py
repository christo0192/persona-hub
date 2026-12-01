"""Where transcripts come from (design 7.1, 7.3): the interface the poller and the job runner
use, with no BigQuery in it.

Two operations, matching the two small queries of design 7.3:
- `detect`: small columns only (never the text) for rows whose source call time is at or after
  `call_window_start` (no upper bound: mis-dated rows sit in future partitions) and, when
  `processed_after` is given, whose `processing_timestamp` is after it.
- `fetch_text`: the text of given transcripts, filtered by the same lower bound, the call ids
  and the lead ids, so the source can prune by partition and clustering.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol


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
    text: str


class TranscriptSource(Protocol):
    def detect(
        self, *, call_window_start: datetime, processed_after: datetime | None
    ) -> list[TranscriptRow]: ...

    def fetch_text(
        self, keys: Sequence[TranscriptKey], *, call_window_start: datetime
    ) -> dict[tuple[str, str], TranscriptText]: ...


def fetch_window_start(keys: Sequence[TranscriptKey], *, margin: timedelta = timedelta(days=1)) -> datetime:
    """The lower partition bound that covers every key: the earliest source call time minus a
    margin. Keys without a recorded source call time cannot be bounded and are refused, so a
    fetch never scans the whole table by accident."""
    times = [k.source_call_at for k in keys]
    if not times or any(t is None for t in times):
        raise ValueError("every key needs its source_call_at to bound the fetch")
    return min(t for t in times if t is not None) - margin
