"""The synthetic transcript id of a caption row, and the one ranking of a call's transcript rows.

A caption row has no transcript id of its own. Its id is a hash of the call id and the row's
processing time, the same in every process (the detect poll, the quality tools, the check
command), 36 characters long: it fits every transcript id column. The prefix is reserved: a real
id that starts with it is refused at detect.

`rank` orders the rows of one call: a real id beats a caption, then the newest processing time,
then the id. Among real ids alone that is the order the poller always used.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

CAPTION_PREFIX = "vtt-"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def caption_id(call_id: str, processing_timestamp: datetime | None) -> str:
    """`vtt-` and 32 hex characters of sha256 over the call id and the processing time (UTC,
    microseconds; `none` when the row has none)."""
    if processing_timestamp is None:
        stamp = "none"
    else:
        if processing_timestamp.tzinfo is None:
            raise ValueError("a caption id needs a processing time with its UTC offset")
        stamp = processing_timestamp.astimezone(UTC).isoformat(timespec="microseconds")
    digest = hashlib.sha256(f"captions\x1f{call_id}\x1f{stamp}".encode()).hexdigest()
    return CAPTION_PREFIX + digest[:32]


def is_caption_id(transcript_id: object) -> bool:
    return isinstance(transcript_id, str) and transcript_id.startswith(CAPTION_PREFIX)


def rank(transcript_id: str, processing_timestamp: datetime | None) -> tuple[int, datetime, str]:
    """The sort key of one transcript row of a call: the greatest is the call's current one."""
    return (0 if is_caption_id(transcript_id) else 1, processing_timestamp or _EPOCH, transcript_id)
