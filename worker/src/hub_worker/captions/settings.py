"""Settings of the caption transcripts, read like `hub_worker.config`.

HUB_CAPTIONS_MODE
  off      (default) the detect query drops rows without a transcript id and only counts them;
           caption jobs already queued wait (`captions_off`, delayed a day, no attempt); the chat
           and the quality tools skip caption keys. Nothing else changes.
  dry_run  rows get their synthetic id and are counted; nothing is recorded or queued, and caption
           jobs already queued wait as with off.
  on       recorded, queued and read.
HUB_CAPTIONS_CATCHUP_PER_NIGHT  caption rows older than the poll window that the nightly sweep
                                records a night, newest first (0: the live flow only)
HUB_CAPTIONS_MAX_CHARS          a converted text longer than this is refused (`captions_too_long`)
HUB_CAPTIONS_UNREAD_WARN        /healthz warns `captions_unread` above this many unread rows
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from hub_worker.config import ConfigError, _get, _int

MODES = ("off", "dry_run", "on")


@dataclass(frozen=True)
class CaptionSettings:
    mode: str = "off"
    catchup_per_night: int = 40
    max_chars: int = 150_000
    unread_warn: int = 50

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ConfigError(f"HUB_CAPTIONS_MODE must be one of {', '.join(MODES)}, got {self.mode!r}")

    @property
    def on(self) -> bool:
        return self.mode == "on"

    @property
    def off(self) -> bool:
        return self.mode == "off"

    def describe(self) -> str:
        """One line for `--check`: the mode and the limits (counts only)."""
        return (
            f"captions: mode {self.mode}; catch-up {self.catchup_per_night} a night; "
            f"max {self.max_chars:,} characters; unread warning above {self.unread_warn}"
        )


def load_caption_settings(env: Mapping[str, str] | None = None) -> CaptionSettings:
    env = os.environ if env is None else env
    mode = (_get(env, "HUB_CAPTIONS_MODE", "off") or "off").lower()
    if mode not in MODES:
        raise ConfigError(f"HUB_CAPTIONS_MODE must be one of {', '.join(MODES)}, got {mode!r}")
    return CaptionSettings(
        mode=mode,
        catchup_per_night=_int(env, "HUB_CAPTIONS_CATCHUP_PER_NIGHT", 40, 0, 1000),
        max_chars=_int(env, "HUB_CAPTIONS_MAX_CHARS", 150_000, 10_000, 400_000),
        unread_warn=_int(env, "HUB_CAPTIONS_UNREAD_WARN", 50, 0, 1_000_000),
    )
