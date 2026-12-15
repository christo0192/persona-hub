"""Call transcripts that arrive as meeting captions (WebVTT) without a transcript id.

The source gives each such row a stable synthetic transcript id (`ids.caption_id`), so the job
key, the seen record, the queue, the archive and the chat store keep working unchanged. The
`reader.CaptionReader` wraps the transcript source: right after the read, before anything else
sees the text, it turns every caption text into the internal turn format (`convert.convert`),
replaces every speaker display name by a fixed role label and masks the same names inside the
speech. When the advisor and the lead cannot be told apart for certain the call is refused with
a fixed code, never guessed (`roles.decide`).

`settings.CaptionSettings` (HUB_CAPTIONS_MODE, default off) switches it: off changes nothing but
the counts. `python -m hub_worker.captions` is the read-only check before switching it on.
"""

from hub_worker.captions.ids import CAPTION_PREFIX, caption_id, is_caption_id, rank
from hub_worker.captions.settings import CaptionSettings, load_caption_settings

__all__ = [
    "CAPTION_PREFIX",
    "CaptionSettings",
    "caption_id",
    "is_caption_id",
    "load_caption_settings",
    "rank",
]
