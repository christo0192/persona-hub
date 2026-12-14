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
HUB_RETENTION_RETURN_RUN_MAX    1..5000   default 500  leads coming back a facts run at most (each
    one needs its whole call history looked up first; named leads first, then the most recently
    active; the rest come back in a later run)

The nightly mirror of finished analysis to the warehouse archive (hub_worker.archive):

HUB_ARCHIVE_MODE                off | dry_run | on   default off
    off: nothing is read, sent, built or checked (the other archive settings and the `archive`
    object are not even read at start; `--check` still reports a problem with them). dry_run: the
    documents and digests are built and the rows and bytes counted; nothing is sent and nothing is
    marked. on: the changed leads are sent in load jobs and marked; needs
    HUB_BQ_ARCHIVE_CREDENTIALS and the `archive` object of the private sources file, else the step
    says "not configured" and does nothing.
HUB_ARCHIVE_BATCH               100..5000   default 200    leads a load job
HUB_ARCHIVE_NIGHT_MAX           0..20000    default 5000   leads sent a night at most
HUB_ARCHIVE_SWEEP_DAYS          1..31       default 7      the full check of every analysed lead is
    spread over this many nights (1: every lead every night)
HUB_ARCHIVE_MINUTES             1..120      default 20     time budget of the nightly step
HUB_BQ_ARCHIVE_CREDENTIALS      path        unset          the key the archive writes with (the read
    key's file or a separate writer key)
HUB_BQ_DAY_ARCHIVE_MAX_BYTES    100 MB..50 GB  default 5 GB  the `archive` allowance of the day
    account: every read-back query of an IST day
HUB_BQ_ARCHIVE_QUERY_MAX_BYTES  10 MB..10 GB   default 2 GB  the cap of one read-back query
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hub_worker.config import ConfigError, _get, _int

RETENTION_MODES = ("off", "dry_run", "on")
ARCHIVE_MODES = ("off", "dry_run", "on")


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
        return_run_max=_int(env, "HUB_RETENTION_RETURN_RUN_MAX", 500, 1, 5000),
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


@dataclass(frozen=True)
class ArchiveSettings:
    mode: str = "off"
    batch: int = 200
    night_max: int = 5_000
    credentials_path: Path | None = None
    day_max_bytes: int = 5_000_000_000
    query_max_bytes: int = 2_000_000_000
    sweep_days: int = 7
    minutes: int = 20

    def __post_init__(self) -> None:
        if self.mode not in ARCHIVE_MODES:
            raise ValueError(f"archive mode must be one of {', '.join(ARCHIVE_MODES)}")

    @property
    def on(self) -> bool:
        return self.mode == "on"

    @property
    def dry_run(self) -> bool:
        return self.mode == "dry_run"


def load_archive_settings(
    env: Mapping[str, str] | None = None, *, check_all: bool = False
) -> ArchiveSettings:
    """The archive settings. With the mode off (the default) nothing else is read, so a wrong
    archive setting cannot stop the worker; `check_all` (for `--check`) reads and checks every one
    whatever the mode."""
    env = os.environ if env is None else env
    mode = _choice(env, "HUB_ARCHIVE_MODE", "off", ARCHIVE_MODES)
    if mode == "off" and not check_all:
        return ArchiveSettings()
    raw = _get(env, "HUB_BQ_ARCHIVE_CREDENTIALS", None)
    creds = Path(raw).expanduser() if raw else None
    if creds is not None and not creds.is_file():
        raise ConfigError("HUB_BQ_ARCHIVE_CREDENTIALS must name an existing service-account key file")
    day = _int(env, "HUB_BQ_DAY_ARCHIVE_MAX_BYTES", 5_000_000_000, 100_000_000, 50_000_000_000)
    query = _int(env, "HUB_BQ_ARCHIVE_QUERY_MAX_BYTES", 2_000_000_000, 10_000_000, 10_000_000_000)
    if query > day:
        raise ConfigError(
            f"HUB_BQ_ARCHIVE_QUERY_MAX_BYTES ({query}) must not be above HUB_BQ_DAY_ARCHIVE_MAX_BYTES ({day})"
        )
    return ArchiveSettings(
        mode=mode,
        batch=_int(env, "HUB_ARCHIVE_BATCH", 200, 100, 5000),
        night_max=_int(env, "HUB_ARCHIVE_NIGHT_MAX", 5_000, 0, 20_000),
        credentials_path=creds,
        day_max_bytes=day,
        query_max_bytes=query,
        sweep_days=_int(env, "HUB_ARCHIVE_SWEEP_DAYS", 7, 1, 31),
        minutes=_int(env, "HUB_ARCHIVE_MINUTES", 20, 1, 120),
    )


def archive_check_line(settings: ArchiveSettings, has_archive_object: bool) -> str:
    """`--check`: whether the archive is configured (a key and the `archive` object of the private
    sources file), its mode and limits; never a table name."""
    s = settings
    limits = (
        f"mode {s.mode}, batch {s.batch}, night max {s.night_max}, full check over {s.sweep_days} nights, "
        f"{s.minutes} min; read-back {s.day_max_bytes / 1e9:.3f} GB a day and "
        f"{s.query_max_bytes / 1e9:.3f} GB a query"
    )
    checks = (
        ("no HUB_BQ_ARCHIVE_CREDENTIALS", s.credentials_path is not None),
        ("no archive object in sources.json", has_archive_object),
    )
    missing = [what for what, ok in checks if not ok]
    if not missing:
        return f"archive: configured ({limits})"
    return f"archive: not configured ({'; '.join(missing)}; {limits})"
