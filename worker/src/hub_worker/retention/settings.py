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
HUB_RETENTION_ANALYSED_MODE     off | dry_run | on   default off
    The quiet leads that WERE analysed (hub_worker.retention.step). off: never touched. dry_run:
    the night step counts how many are proven, changed or unproven (it runs the read-only proof
    query when the archive is configured) and deletes nothing. on: a lead whose current document
    the warehouse archive provably holds is removed, with a removal record its restore needs. `on`
    is refused at start unless HUB_RETENTION_MODE=on and HUB_ARCHIVE_MODE=on.
HUB_RETENTION_NIGHT_MAX_ANALYSED  0..10000  default 1500  analysed leads removed a night at most

The restore of a lead that comes back after being removed with its analysis (hub_worker.archive.restore):

HUB_RESTORE_MODE                on | hold   default on   (there is no off: a returning lead must never
    silently lose its analysis) hold: no archive read; the lead's transcripts wait until the wait
    below runs out
HUB_RESTORE_BATCH               1..1000     default 200    leads one archive read fetches
HUB_RESTORE_DAY_MAX             1..20000    default 1000   restores an IST day at most
HUB_RESTORE_WAIT_HOURS          1..168      default 48     after this long a pending restore fails
    (wait_expired) and the lead's new transcripts go on to be analysed without it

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
    analysed_mode: str = "off"
    night_max_analysed: int = 1_500

    def __post_init__(self) -> None:
        if self.mode not in RETENTION_MODES:
            raise ValueError(f"retention mode must be one of {', '.join(RETENTION_MODES)}")
        if self.analysed_mode not in RETENTION_MODES:
            raise ValueError(f"analysed retention mode must be one of {', '.join(RETENTION_MODES)}")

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

    @property
    def analysed_on(self) -> bool:
        return self.analysed_mode == "on"

    @property
    def analysed_counting(self) -> bool:
        """The night step looks at the quiet analysed leads (dry_run or on)."""
        return self.analysed_mode != "off"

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
    mode = _choice(env, "HUB_RETENTION_MODE", "off", RETENTION_MODES)
    analysed = _choice(env, "HUB_RETENTION_ANALYSED_MODE", "off", RETENTION_MODES)
    if analysed == "on":
        archive = _choice(env, "HUB_ARCHIVE_MODE", "off", ARCHIVE_MODES)
        if mode != "on" or archive != "on":
            raise ConfigError(
                "HUB_RETENTION_ANALYSED_MODE=on needs HUB_RETENTION_MODE=on and HUB_ARCHIVE_MODE=on "
                "(an analysed lead is removed only while its analysis is mirrored to the archive)"
            )
    return RetentionSettings(
        mode=mode,
        analysed_mode=analysed,
        night_max_analysed=_int(env, "HUB_RETENTION_NIGHT_MAX_ANALYSED", 1_500, 0, 10_000),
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
    s = settings
    analysed = (
        f"; analysed leads: {s.analysed_mode}, night max {s.night_max_analysed}"
        if s.analysed_counting
        else "; analysed leads: off"
    )
    if not s.counting:
        return "retention: off" + (analysed if s.analysed_counting else "")
    return (
        f"retention: {s.mode}; months back {s.months_back}, quiet {s.quiet_days} days, grace "
        f"{s.grace_days} days, keep enrolled {'on' if s.keep_enrolled else 'off'}; night max "
        f"{s.night_max}, batch {s.batch}, {s.minutes} min; returning leads a facts run {s.return_run_max}"
        f"{analysed}"
    )


RESTORE_MODES = ("on", "hold")


@dataclass(frozen=True)
class RestoreSettings:
    mode: str = "on"
    batch: int = 200
    day_max: int = 1_000
    wait_hours: int = 48

    def __post_init__(self) -> None:
        if self.mode not in RESTORE_MODES:
            raise ValueError(f"restore mode must be one of {', '.join(RESTORE_MODES)}")

    @property
    def hold(self) -> bool:
        return self.mode == "hold"


def load_restore_settings(env: Mapping[str, str] | None = None) -> RestoreSettings:
    env = os.environ if env is None else env
    return RestoreSettings(
        mode=_choice(env, "HUB_RESTORE_MODE", "on", RESTORE_MODES),
        batch=_int(env, "HUB_RESTORE_BATCH", 200, 1, 1000),
        day_max=_int(env, "HUB_RESTORE_DAY_MAX", 1_000, 1, 20_000),
        wait_hours=_int(env, "HUB_RESTORE_WAIT_HOURS", 48, 1, 168),
    )


def restore_check_line(settings: RestoreSettings, reader_configured: bool) -> str:
    """`--check`: the restore's mode and limits, and whether the archive can be read back."""
    s = settings
    where = "archive readable"
    if not reader_configured:
        where = "archive NOT configured (pending restores wait, then fail)"
    return f"restore: {s.mode}; batch {s.batch}, {s.day_max} a day, wait {s.wait_hours} h; {where}"


def load_archive_read_limits(env: Mapping[str, str] | None = None) -> tuple[int, int]:
    """(the day account's `archive` allowance, the cap of one read-back query): read whatever
    HUB_ARCHIVE_MODE says, because a lead removed with its analysis is restored even after the
    mirror is switched off."""
    env = os.environ if env is None else env
    day = _int(env, "HUB_BQ_DAY_ARCHIVE_MAX_BYTES", 5_000_000_000, 100_000_000, 50_000_000_000)
    query = _int(env, "HUB_BQ_ARCHIVE_QUERY_MAX_BYTES", 2_000_000_000, 10_000_000, 10_000_000_000)
    if query > day:
        raise ConfigError(
            f"HUB_BQ_ARCHIVE_QUERY_MAX_BYTES ({query}) must not be above HUB_BQ_DAY_ARCHIVE_MAX_BYTES ({day})"
        )
    return day, query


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
