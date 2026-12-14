"""Retention settings, read like `hub_worker.config` (bounds checked, safe defaults).

HUB_RETENTION_MODE              off | dry_run | on   default off
    off: nothing changes anywhere. dry_run: the facts sync and the nightly step only count what
    they would skip or delete; every write is the same as with off. on: the facts sync stops
    inserting leads that are not working, writes India ids only for stored leads and ignores old
    re-processed transcripts when it pulls leads; the nightly step deletes quiet leads that were
    never analysed and hold nothing a user entered, then the India ids with no lead.
HUB_RETENTION_MONTHS_BACK       2..6      default 2    entry months that keep a lead (M0 to M-2)
HUB_RETENTION_QUIET_DAYS        30..180   default 60   days of no call, dial or sale before a lead is quiet
HUB_RETENTION_GRACE_DAYS        0..31     default 7    the rule must also fail this many days ago
HUB_RETENTION_KEEP_ENROLLED     on | off  default on   enrolled leads always stay
HUB_RETENTION_NIGHT_MAX         0..60000  default 10000  leads deleted a night at most
HUB_RETENTION_BATCH             100..2000 default 500  leads a transaction
HUB_RETENTION_MINUTES           1..120    default 20   time budget of the nightly step
HUB_RETENTION_RETURN_RUN_MAX    0..5000   default 500  leads coming back a facts run at most (each
    one needs its whole call history looked up first; named leads first, then the most recently
    active; the rest come back in a later run)
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from hub_worker.config import ConfigError, _get, _int

RETENTION_MODES = ("off", "dry_run", "on")


@dataclass(frozen=True)
class RetentionSettings:
    mode: str = "off"
    months_back: int = 2
    quiet_days: int = 60
    grace_days: int = 7
    keep_enrolled: bool = True
    night_max: int = 10_000
    batch: int = 500
    minutes: int = 20
    return_run_max: int = 500

    def __post_init__(self) -> None:
        if self.mode not in RETENTION_MODES:
            raise ValueError(f"retention mode must be one of {', '.join(RETENTION_MODES)}")

    @property
    def on(self) -> bool:
        return self.mode == "on"

    @property
    def dry_run(self) -> bool:
        return self.mode == "dry_run"

    @property
    def counting(self) -> bool:
        """dry_run or on: the facts sync works out what the rule decides."""
        return self.mode != "off"

    def opts(self) -> dict[str, Any]:
        """The options the database functions take (`private.retention_opts`)."""
        return {
            "months": self.months_back,
            "quiet": self.quiet_days,
            "grace": self.grace_days,
            "keep_enrolled": self.keep_enrolled,
        }


def _choice(env: Mapping[str, str], name: str, default: str, choices: tuple[str, ...]) -> str:
    value = (_get(env, name, default) or default).lower()
    if value not in choices:
        raise ConfigError(f"{name} must be one of {', '.join(choices)}, got {value!r}")
    return value


def load_retention_settings(env: Mapping[str, str] | None = None) -> RetentionSettings:
    env = os.environ if env is None else env
    return RetentionSettings(
        mode=_choice(env, "HUB_RETENTION_MODE", "off", RETENTION_MODES),
        months_back=_int(env, "HUB_RETENTION_MONTHS_BACK", 2, 2, 6),
        quiet_days=_int(env, "HUB_RETENTION_QUIET_DAYS", 60, 30, 180),
        grace_days=_int(env, "HUB_RETENTION_GRACE_DAYS", 7, 0, 31),
        keep_enrolled=_choice(env, "HUB_RETENTION_KEEP_ENROLLED", "on", ("on", "off")) == "on",
        night_max=_int(env, "HUB_RETENTION_NIGHT_MAX", 10_000, 0, 60_000),
        batch=_int(env, "HUB_RETENTION_BATCH", 500, 100, 2000),
        minutes=_int(env, "HUB_RETENTION_MINUTES", 20, 1, 120),
        return_run_max=_int(env, "HUB_RETENTION_RETURN_RUN_MAX", 500, 0, 5000),
    )


def check_line(settings: RetentionSettings) -> str:
    """`--check`: the retention mode and its settings (no lead id, no count)."""
    if not settings.counting:
        return "retention: off"
    s = settings
    return (
        f"retention: {s.mode}; months back {s.months_back}, quiet {s.quiet_days} days, grace "
        f"{s.grace_days} days, keep enrolled {'on' if s.keep_enrolled else 'off'}; night max "
        f"{s.night_max}, batch {s.batch}, {s.minutes} min; returning leads a facts run {s.return_run_max}"
    )
