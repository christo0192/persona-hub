"""Settings for the transcript poller, the facts sync, the calls refresh and the lead loads, read
like `hub_worker.config`."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta

from hub_worker.config import ConfigError, _float, _get, _int
from hub_worker.db_size import DbSizeSettings, load_db_size_settings
from hub_worker.retention.settings import RetentionSettings, load_retention_settings


@dataclass(frozen=True)
class PollerSettings:
    # design 7.3 (B1): poll partitions from 48 hours ago, no upper bound; sweep 60 days
    window: timedelta = timedelta(hours=48)
    sweep_window: timedelta = timedelta(days=60)
    # design 7.3 (B2a): processing_timestamp > watermark - 30 minutes
    overlap: timedelta = timedelta(minutes=30)
    # design 7.3 (B2b): close unknown leads after 48 hours, unqualified leads after 60 days
    pending_close_after: timedelta = timedelta(hours=48)
    waiting_close_after: timedelta = timedelta(days=60)
    # design 7.4: a lead qualifies at its first call over 5 minutes
    qualify_ms: int = 300_000
    # the nightly sweep records a row whose call has no row in worker.call yet only when its source
    # call time is this recent (the call may still load); older ones wait for a later night
    sweep_recent: timedelta = timedelta(days=3)

    @property
    def seen_keep_days(self) -> int:
        """Days a final seen row is kept (worker.prune_seen): the sweep window plus 15, never
        under 30, so a pruned row is always outside the window the sweep reads."""
        return max(30, self.sweep_window.days + 15)


@dataclass(frozen=True)
class FactsSettings:
    # design 4.2: calls and activity are read from the watermark minus 2 days
    overlap: timedelta = timedelta(days=2)
    # design 4.7: write in batches of 1,000 rows
    batch_size: int = 1000
    # design 4.5: a lead missing from 3 consecutive runs is removed (soft delete)
    missing_runs_to_remove: int = 3
    # guard: a full-read source that returns fewer than this share of last run's rows fails the run
    shrink_guard_ratio: float = 0.8
    # the guard applies once the last good run had at least this many rows
    shrink_guard_min_rows: int = 20
    # the database-size watch, measured at the end of every facts run (hub_worker.db_size)
    size_watch: DbSizeSettings = field(default_factory=DbSizeSettings)
    # the dials without a call row (lead_dial), with HUB_FACTS_DIALS=on: kept this many IST days
    # back (the loader's cutoff, the run's drop and the nightly prune), at most this many newest
    # a lead, and the window guard: a run whose source dials of the window fall under
    # dials_guard_ratio of the stored ones, or are none (with at least dials_guard_min stored),
    # only adds; a ratio of 0 switches the guard off (sync.dials.guard_holds)
    dials_keep_days: int = 183
    dials_max_per_lead: int = 400
    dials_guard_ratio: float = 0.5
    dials_guard_min: int = 200
    # the pod mapping (sync.pods.mapping_verdict): a read with fewer spellings carrying a pod than
    # pod_map_guard_ratio of the last good read (once that had at least pod_map_guard_min) is held,
    # and so is a read with more than pod_map_max_pods distinct labels; the last good mapping stays
    pod_map_guard_ratio: float = 0.8
    pod_map_guard_min: int = 50
    pod_map_max_pods: int = 40
    # keep only working leads (hub_worker.retention): with the mode on the run stops inserting
    # leads that are not working, looks up the whole call history of a lead coming back before it
    # stores it, writes India ids only for stored leads and pulls leads only for recent transcripts
    retention: RetentionSettings = field(default_factory=RetentionSettings)


def load_poller_settings(env: Mapping[str, str] | None = None) -> PollerSettings:
    env = os.environ if env is None else env
    return PollerSettings(
        window=timedelta(hours=_int(env, "HUB_POLL_WINDOW_H", 48, 1, 24 * 30)),
        sweep_window=timedelta(days=_int(env, "HUB_SWEEP_DAYS", 60, 1, 400)),
        overlap=timedelta(minutes=_int(env, "HUB_POLL_OVERLAP_MIN", 30, 0, 24 * 60)),
        pending_close_after=timedelta(hours=_int(env, "HUB_PENDING_CLOSE_H", 48, 1, 24 * 30)),
        waiting_close_after=timedelta(days=_int(env, "HUB_WAITING_CLOSE_D", 60, 1, 400)),
        qualify_ms=_int(env, "HUB_QUALIFY_MS", 300_000, 1, 3_600_000),
        sweep_recent=timedelta(days=_int(env, "HUB_SWEEP_RECENT_DAYS", 3, 0, 60)),
    )


def load_facts_settings(env: Mapping[str, str] | None = None) -> FactsSettings:
    env = os.environ if env is None else env
    return FactsSettings(
        overlap=timedelta(days=_int(env, "HUB_FACTS_OVERLAP_D", 2, 0, 60)),
        batch_size=_int(env, "HUB_FACTS_BATCH", 1000, 1, 50_000),
        missing_runs_to_remove=_int(env, "HUB_FACTS_MISSING_RUNS", 3, 1, 100),
        shrink_guard_ratio=_float(env, "HUB_FACTS_SHRINK_RATIO", 0.8, 0.0, 1.0),
        shrink_guard_min_rows=_int(env, "HUB_FACTS_SHRINK_MIN_ROWS", 20, 0, 10_000_000),
        size_watch=load_db_size_settings(env),
        dials_keep_days=_int(env, "HUB_FACTS_DIALS_KEEP_DAYS", 183, 30, 730),
        dials_max_per_lead=_int(env, "HUB_FACTS_DIALS_MAX_PER_LEAD", 400, 50, 1000),
        dials_guard_ratio=_float(env, "HUB_FACTS_DIALS_GUARD_RATIO", 0.5, 0.0, 1.0),
        dials_guard_min=_int(env, "HUB_FACTS_DIALS_GUARD_MIN", 200, 0, 1_000_000),
        pod_map_guard_ratio=_float(env, "HUB_POD_MAP_GUARD_RATIO", 0.8, 0.0, 1.0),
        pod_map_guard_min=_int(env, "HUB_POD_MAP_GUARD_MIN", 50, 0, 100_000),
        pod_map_max_pods=_int(env, "HUB_POD_MAP_MAX_PODS", 40, 1, 500),
        retention=load_retention_settings(env),
    )


# HUB_CALLS_REFRESH_MIN: 0 (off), or this many minutes and more
CALLS_REFRESH_MIN_ON = 10
CALLS_REFRESH_MIN_MAX = 180


@dataclass(frozen=True)
class CallsRefreshSettings:
    """The calls refresh (sync.calls_refresh): a calls-only read inside the poll tick when a fresh
    transcript waits for its call row."""

    # minimum minutes between calls reads, the fixed facts runs counted; 0 switches it off (nothing
    # is read or written)
    gap_min: int = 0
    # most refresh reads per IST day
    day_max_reads: int = 48
    # the facts allowance kept back per fixed facts run still due today (and one spare run)
    run_reserve_bytes: int = 4_500_000_000
    # off: refreshes write the kept calls only and leave the dials to the fixed runs
    dials: bool = True

    @property
    def on(self) -> bool:
        return self.gap_min > 0


def load_calls_refresh_settings(env: Mapping[str, str] | None = None) -> CallsRefreshSettings:
    env = os.environ if env is None else env
    gap = _int(env, "HUB_CALLS_REFRESH_MIN", 0, 0, CALLS_REFRESH_MIN_MAX)
    if 0 < gap < CALLS_REFRESH_MIN_ON:
        raise ConfigError(
            f"HUB_CALLS_REFRESH_MIN must be 0 (off) or between {CALLS_REFRESH_MIN_ON} and "
            f"{CALLS_REFRESH_MIN_MAX}, got {gap}"
        )
    dials = (_get(env, "HUB_CALLS_REFRESH_DIALS", "on") or "on").lower()
    if dials not in ("on", "off"):
        raise ConfigError(f"HUB_CALLS_REFRESH_DIALS must be on or off, got {dials!r}")
    return CallsRefreshSettings(
        gap_min=gap,
        day_max_reads=_int(env, "HUB_CALLS_REFRESH_DAY_MAX_READS", 48, 1, 200),
        run_reserve_bytes=_int(
            env, "HUB_CALLS_REFRESH_RUN_RESERVE_BYTES", 4_500_000_000, 1_000_000_000, 50_000_000_000
        ),
        dials=dials == "on",
    )


@dataclass(frozen=True)
class LeadLoadSettings:
    """Load this lead (sync.lead_load): a person asks for a lead the dashboard no longer keeps, and
    the worker looks it up again. Off unless HUB_LEAD_LOAD=on; the database flag lead_load_roles
    decides who may ask."""

    on: bool = False
    # seconds between ticks, in working hours
    every_s: float = 30.0
    # leads claimed in one tick (one pair of reads serves them all)
    batch: int = 25
    # leads loaded in one IST day, everyone together, and asks of one person in one IST day
    day_max: int = 40
    user_day_max: int = 10
    # days a finished request is kept: a loaded lead's grace before the nightly step may remove it
    keep_days: int = 14
    # no answer that the lead is not available before this many seconds after the worker took it
    release_s: int = 90


def load_lead_load_settings(env: Mapping[str, str] | None = None) -> LeadLoadSettings:
    env = os.environ if env is None else env
    mode = (_get(env, "HUB_LEAD_LOAD", "off") or "off").lower()
    if mode not in ("on", "off"):
        raise ConfigError(f"HUB_LEAD_LOAD must be on or off, got {mode!r}")
    return LeadLoadSettings(
        on=mode == "on",
        every_s=float(_int(env, "HUB_LEAD_LOAD_EVERY_S", 30, 10, 120)),
        batch=_int(env, "HUB_LEAD_LOAD_BATCH", 25, 1, 50),
        day_max=_int(env, "HUB_LEAD_LOAD_DAY_MAX", 40, 0, 500),
        user_day_max=_int(env, "HUB_LEAD_LOAD_USER_DAY_MAX", 10, 1, 50),
        keep_days=_int(env, "HUB_LEAD_LOAD_KEEP_DAYS", 14, 1, 31),
        release_s=_int(env, "HUB_LEAD_LOAD_RELEASE_S", 90, 30, 300),
    )


def lead_load_sweep_problem(retention: RetentionSettings, poller: PollerSettings) -> str | None:
    """Why a loaded lead's old transcripts could reach the model, or None. A removed lead had no call
    for HUB_RETENTION_QUIET_DAYS, checked again HUB_RETENTION_GRACE_DAYS earlier, so all its calls
    are older than their sum; the nightly sweep records transcripts of the last HUB_SWEEP_DAYS. A
    `--check` line and a /healthz warning say so; it never stops the worker."""
    oldest = retention.quiet_days + retention.grace_days
    sweep = poller.sweep_window.days
    if oldest > sweep:
        return None
    return (
        f"HUB_SWEEP_DAYS ({sweep}) reaches calls as old as the newest call of a removed lead "
        f"(HUB_RETENTION_QUIET_DAYS + HUB_RETENTION_GRACE_DAYS = {oldest}): a loaded lead's old "
        "transcripts may be recorded by the nightly sweep"
    )
