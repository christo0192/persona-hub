"""The `/healthz` endpoint (design 7.12, 4.7), on the standard library's HTTP server.

Two kinds of answer, because two readers act on it differently. The image's watchdog kills the
worker after /healthz has failed for a while (deploy/worker/hub_watchdog.py), and Fly reports a
failing check; the Cloudflare cron reads Fly's check status (and, where Fly passes it on, its
output) to alert a person. So:

- 503 only for what a restart can cure, the process itself: a loop whose heartbeat is older than
  `max_age_s` (`{"status": "stale", "stale_loops": [...]}`), or no loop at all (`no_loops`).
- 200 for the conditions the design alerts on that a restart cannot cure, as `warnings` in the
  body (`{"status": "warn", ...}`): no successful facts run within `facts_max_age_s` while in
  working hours with a facts source configured (`facts_stale`; the limit follows the facts times,
  see `config.facts_max_age_for`: the longest gap between them plus one hour, 2 hours for the
  hourly schedule), the oldest waiting analysis job older
  than its limit while the model is not paused (`queue_waiting`), the model health record
  failing (`model_health_failing`), and the conditions not read for a while because the
  database did not answer (`monitor_stale`). Also (design 7.8, 10.1, 10.2): today's share of
  quotes that passed the verbatim check under its threshold once enough calls were read
  (`quote_pass_low`), any one user with more lead opens in the last hour than the limit
  (`lead_open_burst`), the last nightly access check finding a difference or failing to run
  (`access_check_failed`), and the weekly quality audit's rolling persona agreement or objection
  recall under its limit (`quality_persona_low`, `quality_objection_recall_low`). The database size
the last facts run measured at or over `HUB_DB_SIZE_WARN_PCT` of `HUB_DB_SIZE_LIMIT_MB`
(`db_size_high`) or at or over `HUB_DB_SIZE_CRIT_PCT` (`db_size_critical`, which replaces the
first); no measurement, or a limit of 0, warns nothing (`hub_worker.db_size`). A paused model
  is information (`info`: `model_paused`, with `model_paused_until`), not a failure. A stale facts
  lane or a locked model subscription must never get the worker killed in a loop, which a 503
  would do. The BigQuery day account (sources.bq_day) adds `bq_day_high`, `bq_day_spent` and
  `bq_day_unsaved` with its figures (`bq_day_conditions`), also never a 503. The weekly limit
  floor (model_limit) adds `model_floor_reached` (with the left percent and the reset time;
  `queue_waiting` is then left out: the jobs wait on purpose) and `model_limit_unread` (the floor
  is on and no valid limit reading has been taken for 30 minutes in working hours), both read
  from the guard itself at request time (`model_limit_conditions`), also never a 503. A health
  record `held` (the probe was not run because the floor holds) is not `model_health_failing`.
  With the lead chat on (HUB_CHAT=on): `chat_failing` when today at least 5 chat requests failed
  and at least half as many as the model ran, and the information `chat_closed` (with
  `chat_reason`) while chat is not open in working hours; the `chat` loop's heartbeat is checked
  like every loop's; `chat_prompt_invalid` when HUB_CHAT is on but the chat prompt cannot be
  used (chat then stays disabled; never a 503). With chat off the body is unchanged. With the call
  transcripts on (HUB_CHAT_TX=on) and their prompt v2 not usable, chat runs on v1 and the warning
  `chat_prompt_invalid` shows next to chat's own figures; the information `chat_bq_spent` shows
  while chat's own BigQuery allowance (the day account's `chat` kind) is spent, by design not a
  warning (`bq_day_high` and `bq_day_spent` keep their meaning for `facts` and `transcripts`).
  The removal of analysed leads and their restore (hub_worker.archive.restore) add
  `restore_pending_long` (restores pending with 2 tries or more, or for over 6 hours),
  `restore_failed` and `restore_partial` (records in those states, counted), `restore_row_missing`
  (a restore failed because its archive row was missing), `archive_query_cap_low` (a read-back query
  was refused for size), `archive_mirror_overdue` (HUB_ARCHIVE_MODE on and no
  mirror night for two nights) and `archive_key_missing` (HUB_ARCHIVE_MODE on without
  HUB_BQ_ARCHIVE_CREDENTIALS), with the restore figures; never a 503. The caption transcripts
  (hub_worker.captions) add `captions_unread` (the last sweep left more than
  HUB_CAPTIONS_UNREAD_WARN rows without a transcript id unread) and `captions_refused_high` (with
  HUB_CAPTIONS_MODE on, over a quarter of at least 10 caption jobs of the last 7 days refused), with
  their figures once a sweep counted them; never a 503. With the lead loads on (HUB_LEAD_LOAD=on):
  `lead_load_failing` (today at least 3 loads failed and no fewer than were loaded),
  `lead_load_probe` (one person got 8 or more "not available" answers today: someone may be trying
  ids; the count only, never who), `lead_load_queue_old` (a request has waited over 30 minutes in
  working hours) and `lead_load_sweep_overlap` (HUB_SWEEP_DAYS reaches a loaded lead's old calls),
  with their figures; nothing while they are off; never a 503.

The body holds names of loops and conditions, ages in seconds, counts, rates and the pause time
only, never lead data and never who. Any other path is 404. Requests are not logged.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from hub_worker.db_size import MB, DbSizeSettings, size_level, size_pct
from hub_worker.model_limit import UNREAD_WARN_S, GuardSnapshot
from hub_worker.sources.bq_day import CHAT as BQ_CHAT
from hub_worker.sources.bq_day import GB as BQ_GB
from hub_worker.sources.bq_day import HIGH_SHARE as BQ_HIGH_SHARE
from hub_worker.sources.bq_day import KINDS as BQ_KINDS
from hub_worker.sources.bq_day import LOOKUP as BQ_LOOKUP
from hub_worker.sources.bq_day import DaySnapshot

HEALTH_PATH = "/healthz"
WARNINGS = (
    "facts_stale", "queue_waiting", "model_health_failing", "monitor_stale", "quote_pass_low",
    "lead_open_burst", "access_check_failed", "quality_persona_low", "quality_objection_recall_low",
    "db_size_high", "db_size_critical", "bq_day_high", "bq_day_spent", "bq_day_unsaved",
    "model_floor_reached", "model_limit_unread", "chat_failing", "chat_prompt_invalid",
    "restore_pending_long", "restore_failed", "restore_partial", "restore_row_missing",
    "archive_query_cap_low", "archive_mirror_overdue", "archive_key_missing", "captions_unread",
    "captions_refused_high", "lead_load_failing", "lead_load_probe", "lead_load_queue_old",
    "lead_load_sweep_overlap",
)  # fmt: skip
INFO = ("model_paused", "chat_closed", "chat_bq_spent")


def bq_day_conditions(snap: DaySnapshot) -> tuple[list[str], dict[str, Any]]:
    """The BigQuery day account's warnings and figures (sources.bq_day), read from the account
    itself at request time, so they show even while the monitor cannot read the database:
    `bq_day_high` when either allowance is at or over 80% used, `bq_day_spent` when one is used
    up (a read of it was refused today, or its bytes reached the limit; a spent kind does not
    also count as high), `bq_day_unsaved` when the day could not be read or saved (BigQuery
    reads stopped). Figures in GB (10^9 bytes), three decimals."""
    warnings: list[str] = []
    if any(snap.spent[k] for k in BQ_KINDS):
        warnings.append("bq_day_spent")
    if any(not snap.spent[k] and snap.share(k) >= BQ_HIGH_SHARE for k in BQ_KINDS):
        warnings.append("bq_day_high")
    if snap.stopped:
        warnings.append("bq_day_unsaved")
    body: dict[str, Any] = {"bq_day": snap.day.isoformat()}
    for k in BQ_KINDS:
        body[f"bq_{k}_used_gb"] = round(snap.used[k] / BQ_GB, 3)
        body[f"bq_{k}_limit_gb"] = round(snap.limits[k] / BQ_GB, 3)
    return warnings, body


def _iso(t: float | None) -> str | None:
    return None if t is None else datetime.fromtimestamp(t, UTC).isoformat()


def model_limit_conditions(snap: GuardSnapshot, now: float) -> tuple[list[str], dict[str, Any]]:
    """The weekly limit floor's warnings and figures (model_limit), read from the guard itself:
    `model_floor_reached` while model calls are stopped by the floor, `model_limit_unread` when
    the floor is on and no valid reading has been taken for 30 minutes in working hours. Nothing
    when the floor is off."""
    if not snap.on:
        return [], {}
    warnings: list[str] = []
    stopped = snap.stopped(now)
    if stopped:
        warnings.append("model_floor_reached")
    elif snap.in_window and snap.unread_since is not None and now - snap.unread_since >= UNREAD_WARN_S:
        warnings.append("model_limit_unread")
    w = snap.weekly
    body: dict[str, Any] = {
        "model_floor_pct": snap.floor_pct,
        "model_left_pct": None if w is None else round(w.left_percent, 1),
        "model_limit_resets_at": None if w is None else _iso(w.resets_at),
        "model_stopped_until": _iso(snap.stopped_until) if stopped else None,
        "model_limit_read_age_s": None if snap.read_at is None else int(max(0.0, now - snap.read_at)),
    }
    return warnings, body


@dataclass(frozen=True)
class MonitorReading:
    """What the monitor loop last read from the database (ages as of `read_at`, in seconds).
    Ages already start no earlier than today's working-hours start, so a night does not count
    as a stale lane or a long wait."""

    read_at: float  # clock time of the read
    in_window: bool  # in working hours when read
    facts_configured: bool
    facts_age_s: float | None  # since the last good facts run; None when there was none
    waiting_jobs: int
    oldest_wait_s: float | None  # the oldest queued or delayed job; None when none waits
    model_paused: bool
    model_paused_until: str | None  # ISO time, or None
    model_health_status: str | None  # the last health record's status; None when none yet
    model_health_age_s: float | None
    # design 7.8: today's (IST) analysed calls that checked at least one quote, and the share of
    # checked quotes that passed (None when no quote was checked today)
    quote_calls_today: int = 0
    quote_pass_rate_today: float | None = None
    # design 10.1: users over the lead-open limit in the last hour, and the highest count
    lead_open_users_over: int = 0
    lead_open_max: int = 0
    # design 10.2: the last nightly access check: ok, failed (a difference) or error; None: never ran
    access_check_status: str | None = None
    access_check_differences: int = 0
    # design 7.8: the weekly quality audit's rolling measures under their limits (flags it wrote)
    quality_persona_low: bool = False
    quality_recall_low: bool = False
    # the database size the last facts run measured (hub_worker.db_size), and its age; None when
    # never measured
    db_size_bytes: int | None = None
    db_size_age_s: float | None = None
    # the lead chat, read only while HUB_CHAT is on: today's (IST) model runs and failed requests,
    # and why chat is closed in working hours (None when open)
    chat_on: bool = False
    chat_ran_today: int = 0
    chat_failed_today: int = 0
    chat_reason: str | None = None
    # HUB_CHAT=on but the chat prompt cannot be used: the worker runs with chat disabled
    chat_prompt_invalid: bool = False
    # the restore of leads removed with their analysis (hub_worker.archive.restore): pending now,
    # pending for over 6 hours, failed because the archive row was missing; and the archive mirror:
    # on but not run for two nights, on without its key
    restore_pending: int = 0
    restore_pending_long: int = 0  # pending with 2 tries or more, or for over 6 hours
    restore_row_missing: int = 0
    restore_failed: int = 0  # records in state failed (a restore given up; resolved by hand)
    restore_partial: int = 0  # records in state partial (restored with something left out)
    # leads waiting because a read-back query was refused for size: pending restores, and the last
    # night's unproven leads (the per-query cap is too low for that day's partition)
    restore_too_large: int = 0
    proof_too_large: int = 0
    archive_mirror_overdue: bool = False
    archive_key_missing: bool = False
    # the caption transcripts (hub_worker.captions): rows without a transcript id the last sweep
    # left unread (None: no sweep has counted them yet), the mode, and with the mode on the caption
    # jobs finished in the last 7 days and those a caption refusal ended (None: not read)
    captions_unread: int | None = None
    captions_mode: str | None = None
    captions_refused_7d: int | None = None
    captions_finished_7d: int | None = None
    # the lead loads, read only while HUB_LEAD_LOAD is on: today's loads and failures, the most "not
    # available" answers one person got today, the oldest queued request's age, and whether
    # HUB_SWEEP_DAYS reaches a loaded lead's old calls
    lead_load_on: bool = False
    lead_load_loaded_today: int = 0
    lead_load_failed_today: int = 0
    lead_load_probe_max: int = 0
    lead_load_oldest_queued_s: int = 0
    lead_load_sweep_overlap: bool = False


# chat_failing: at least this many failed chat requests today, and at least half of the runs
CHAT_FAILING_MIN = 5
# captions_refused_high: more than this share of at least CAPTIONS_REFUSED_MIN caption jobs
CAPTIONS_REFUSED_SHARE = 0.25
CAPTIONS_REFUSED_MIN = 10


def captions_conditions(reading: MonitorReading, unread_warn: int) -> tuple[list[str], dict[str, Any]]:
    """The caption transcripts' warnings and figures: `captions_unread` when the last sweep left more
    than `unread_warn` rows without a transcript id unread (with the mode off or dry_run all of
    them, with it on the ones the catch-up deferred), `captions_refused_high` when, with the mode
    on, more than a quarter of the caption jobs finished in the last 7 days (at least 10) ended with
    a caption refusal. Nothing at all before a sweep counted them, so the body is then as before."""
    if reading.captions_unread is None and reading.captions_finished_7d is None:
        return [], {}
    warnings: list[str] = []
    if reading.captions_unread is not None and reading.captions_unread > unread_warn:
        warnings.append("captions_unread")
    finished, refused = reading.captions_finished_7d or 0, reading.captions_refused_7d or 0
    if finished >= CAPTIONS_REFUSED_MIN and refused > CAPTIONS_REFUSED_SHARE * finished:
        warnings.append("captions_refused_high")
    body: dict[str, Any] = {
        "captions_mode": reading.captions_mode,
        "captions_unread": reading.captions_unread,
    }
    if reading.captions_finished_7d is not None:
        body["captions_finished_7d"] = finished
        body["captions_refused_7d"] = refused
    return warnings, body


# lead_load_failing: at least this many failed loads today, and no fewer than were loaded
LEAD_LOAD_FAILING_MIN = 3
# lead_load_probe: one person with this many "not available" answers today
LEAD_LOAD_PROBE_MIN = 8
# lead_load_queue_old: a request queued this long in working hours
LEAD_LOAD_QUEUE_OLD_S = 1800


def lead_load_conditions(reading: MonitorReading) -> tuple[list[str], dict[str, Any]]:
    """The lead loads' warnings and figures; nothing at all while they are off."""
    if not reading.lead_load_on:
        return [], {}
    warnings: list[str] = []
    failed, loaded = reading.lead_load_failed_today, reading.lead_load_loaded_today
    if failed >= LEAD_LOAD_FAILING_MIN and failed >= loaded:
        warnings.append("lead_load_failing")
    if reading.lead_load_probe_max >= LEAD_LOAD_PROBE_MIN:
        warnings.append("lead_load_probe")
    if reading.in_window and reading.lead_load_oldest_queued_s > LEAD_LOAD_QUEUE_OLD_S:
        warnings.append("lead_load_queue_old")
    if reading.lead_load_sweep_overlap:
        warnings.append("lead_load_sweep_overlap")
    return warnings, {
        "lead_load_loaded_today": loaded,
        "lead_load_failed_today": failed,
        "lead_load_probe_max": reading.lead_load_probe_max,
        "lead_load_oldest_queued_s": reading.lead_load_oldest_queued_s,
    }


def retention_conditions(reading: MonitorReading) -> tuple[list[str], dict[str, Any]]:
    """The restore's and the archive's warnings and figures: `restore_pending_long` (restores
    pending with 2 tries or more, or for over 6 hours: their leads' transcripts wait),
    `restore_failed` and `restore_partial` (records in those states, with the counts: a person
    looks, then `--restore-lead` or `--restore-drop`), `restore_row_missing` (a restore failed
    because the archive row was missing: an error, the proof had found it), `archive_query_cap_low`
    (a read-back query was refused for size: HUB_BQ_ARCHIVE_QUERY_MAX_BYTES is too low for that
    day's partition), `archive_mirror_overdue` (the mirror is on but has not run for two nights),
    `archive_key_missing` (the mirror is on without HUB_BQ_ARCHIVE_CREDENTIALS). Nothing at all
    while none applies and nothing is pending, so the body is then as before."""
    warnings: list[str] = []
    if reading.restore_pending_long:
        warnings.append("restore_pending_long")
    if reading.restore_failed:
        warnings.append("restore_failed")
    if reading.restore_partial:
        warnings.append("restore_partial")
    if reading.restore_row_missing:
        warnings.append("restore_row_missing")
    if reading.restore_too_large or reading.proof_too_large:
        warnings.append("archive_query_cap_low")
    if reading.archive_mirror_overdue:
        warnings.append("archive_mirror_overdue")
    if reading.archive_key_missing:
        warnings.append("archive_key_missing")
    if not warnings and not reading.restore_pending:
        return [], {}
    return warnings, {
        "restore_pending": reading.restore_pending,
        "restore_pending_long": reading.restore_pending_long,
        "restore_failed": reading.restore_failed,
        "restore_partial": reading.restore_partial,
        "restore_row_missing": reading.restore_row_missing,
        "restore_too_large": reading.restore_too_large,
        "proof_too_large": reading.proof_too_large,
    }


def chat_conditions(reading: MonitorReading) -> tuple[list[str], list[str], dict[str, Any]]:
    """The lead chat's warning, information and figures; nothing at all while chat is off, so
    the body is then exactly as without chat. HUB_CHAT=on without a usable prompt warns
    `chat_prompt_invalid` (chat runs disabled; a restart cannot cure it)."""
    if reading.chat_prompt_invalid and not reading.chat_on:
        return ["chat_prompt_invalid"], [], {}
    if not reading.chat_on:
        return [], [], {}
    warnings: list[str] = ["chat_prompt_invalid"] if reading.chat_prompt_invalid else []
    info: list[str] = []
    failed, ran = reading.chat_failed_today, reading.chat_ran_today
    if failed >= CHAT_FAILING_MIN and failed >= ran / 2:
        warnings.append("chat_failing")
    if reading.in_window and reading.chat_reason:
        info.append("chat_closed")
    body = {"chat_ran_today": ran, "chat_failed_today": failed,
            "chat_reason": reading.chat_reason if reading.in_window else None}  # fmt: skip
    return warnings, info, body


@dataclass(frozen=True)
class MonitorLimits:
    # design 4.7: no good facts run in 2 hours, for the hourly schedule; the worker passes the
    # limit for its facts times (Settings.health_facts_max_age_s)
    facts_max_age_s: float = 7200.0
    queue_max_wait_s: float = 1800.0  # design 4.7: a call waiting over 30 minutes
    reading_max_age_s: float = 300.0  # the monitor loop reads every minute
    quote_pass_min: float = 0.97  # design 7.8: alert if the daily quote pass rate is under 97%
    quote_min_calls: int = 20  # no alert on a sample smaller than this many calls
    # the hosted plan's size limit and the warning lines (HUB_DB_SIZE_*); limit 0: watch off
    db_size: DbSizeSettings = field(default_factory=DbSizeSettings)
    # captions_unread above this many unread caption rows (HUB_CAPTIONS_UNREAD_WARN)
    captions_unread_warn: int = 50


def _age(value: float | None, elapsed: float) -> int | None:
    return None if value is None else int(value + elapsed)


def conditions(reading: MonitorReading | None, now: float, limits: MonitorLimits) -> dict[str, Any]:
    """The warnings, information and numbers of the body (never a status code: none of these
    makes /healthz fail)."""
    if reading is None:
        return {"warnings": ["monitor_stale"], "info": [], "monitor_age_s": None}
    elapsed = max(0.0, now - reading.read_at)
    warnings: list[str] = []
    info: list[str] = []
    facts_age = _age(reading.facts_age_s, elapsed)
    oldest = _age(reading.oldest_wait_s, elapsed)
    facts_late = facts_age is None or facts_age > limits.facts_max_age_s
    if reading.in_window and reading.facts_configured and facts_late:
        warnings.append("facts_stale")
    queue_late = oldest is not None and oldest > limits.queue_max_wait_s
    if reading.in_window and not reading.model_paused and queue_late:
        warnings.append("queue_waiting")
    if reading.model_health_status not in (None, "ok", "held"):
        warnings.append("model_health_failing")
    if elapsed > limits.reading_max_age_s:
        warnings.append("monitor_stale")
    rate = reading.quote_pass_rate_today
    enough = reading.quote_calls_today >= limits.quote_min_calls
    if rate is not None and enough and rate < limits.quote_pass_min:
        warnings.append("quote_pass_low")
    if reading.lead_open_users_over > 0:
        warnings.append("lead_open_burst")
    if reading.access_check_status in ("failed", "error"):
        warnings.append("access_check_failed")
    if reading.quality_persona_low:
        warnings.append("quality_persona_low")
    if reading.quality_recall_low:
        warnings.append("quality_objection_recall_low")
    size_bytes = reading.db_size_bytes if limits.db_size.on else None
    level = size_level(size_bytes, limits.db_size)
    if level == "critical":
        warnings.append("db_size_critical")
    elif level == "high":
        warnings.append("db_size_high")
    pct = size_pct(size_bytes, limits.db_size)
    if reading.model_paused:
        info.append("model_paused")
    chat_warnings, chat_info, chat_body = chat_conditions(reading)
    warnings.extend(chat_warnings)
    info.extend(chat_info)
    kept_warnings, kept_body = retention_conditions(reading)
    warnings.extend(kept_warnings)
    caption_warnings, caption_body = captions_conditions(reading, limits.captions_unread_warn)
    warnings.extend(caption_warnings)
    load_warnings, load_body = lead_load_conditions(reading)
    warnings.extend(load_warnings)
    return {
        **chat_body,
        **kept_body,
        **caption_body,
        **load_body,
        "warnings": warnings,
        "info": info,
        "facts_age_s": facts_age if reading.facts_configured else None,
        "waiting_jobs": reading.waiting_jobs,
        "oldest_wait_s": oldest,
        "model_paused_until": reading.model_paused_until if reading.model_paused else None,
        "model_health": reading.model_health_status,
        "model_health_age_s": _age(reading.model_health_age_s, elapsed),
        "monitor_age_s": int(elapsed),
        "quote_pass_rate": None if rate is None else round(rate, 4),
        "quote_calls": reading.quote_calls_today,
        "lead_open_users_over": reading.lead_open_users_over,
        "lead_open_max": reading.lead_open_max,
        "access_check": reading.access_check_status,
        "access_check_differences": reading.access_check_differences,
        "db_size_mb": None if size_bytes is None else round(size_bytes / MB, 1),
        "db_size_limit_mb": limits.db_size.limit_mb,
        "db_size_pct": None if pct is None else round(pct, 1),
        "db_size_age_s": _age(reading.db_size_age_s, elapsed) if size_bytes is not None else None,
    }


def evaluate(
    heartbeats: Mapping[str, float],
    now: float,
    max_age_s: float,
    reading: Callable[[], MonitorReading | None] | None = None,
    limits: MonitorLimits | None = None,
    bq_day: Callable[[], DaySnapshot | None] | None = None,
    model_limit: Callable[[], GuardSnapshot | None] | None = None,
) -> tuple[int, dict[str, Any]]:
    """(status code, body). Without `reading` (and `bq_day`, `model_limit`) the body is the loop
    result alone."""
    extra = conditions(reading(), now, limits or MonitorLimits()) if reading is not None else None
    snap = bq_day() if bq_day is not None else None
    if snap is not None:
        bq_warnings, bq_body = bq_day_conditions(snap)
        extra = extra if extra is not None else {"warnings": [], "info": []}
        extra = {**extra, **bq_body, "warnings": [*extra["warnings"], *bq_warnings]}
        if BQ_CHAT in snap.limits:  # chat's own allowance: figures, and information when spent
            extra[f"bq_{BQ_CHAT}_used_gb"] = round(snap.used[BQ_CHAT] / BQ_GB, 3)
            extra[f"bq_{BQ_CHAT}_limit_gb"] = round(snap.limits[BQ_CHAT] / BQ_GB, 3)
            if snap.spent.get(BQ_CHAT):
                extra = {**extra, "info": [*extra["info"], "chat_bq_spent"]}
        if BQ_LOOKUP in snap.limits:  # the lead loads' own allowance: figures only
            extra[f"bq_{BQ_LOOKUP}_used_gb"] = round(snap.used[BQ_LOOKUP] / BQ_GB, 3)
            extra[f"bq_{BQ_LOOKUP}_limit_gb"] = round(snap.limits[BQ_LOOKUP] / BQ_GB, 3)
    guard = model_limit() if model_limit is not None else None
    if guard is not None and guard.on:
        limit_warnings, limit_body = model_limit_conditions(guard, now)
        extra = extra if extra is not None else {"warnings": [], "info": []}
        kept = extra["warnings"]
        if "model_floor_reached" in limit_warnings:
            kept = [w for w in kept if w != "queue_waiting"]  # the jobs wait for the floor on purpose
        extra = {**extra, **limit_body, "warnings": [*kept, *limit_warnings]}
    if not heartbeats:
        return 503, {"status": "no_loops", "stale_loops": [], **(extra or {})}
    stale = sorted(name for name, beat in heartbeats.items() if now - beat >= max_age_s)
    if stale:
        return 503, {"status": "stale", "stale_loops": stale, **(extra or {})}
    if extra is None:
        return 200, {"status": "ok"}
    return 200, {"status": "warn" if extra["warnings"] else "ok", **extra}


class HealthServer:
    def __init__(
        self,
        host: str,
        port: int,
        heartbeats: Callable[[], Mapping[str, float]],
        *,
        clock: Callable[[], float] = time.time,
        max_age_s: float = 120.0,
        reading: Callable[[], MonitorReading | None] | None = None,
        limits: MonitorLimits | None = None,
        bq_day: Callable[[], DaySnapshot | None] | None = None,
        model_limit: Callable[[], GuardSnapshot | None] | None = None,
    ) -> None:
        self.host = host
        self._bq_day = bq_day
        self._model_limit = model_limit
        self.port = port
        self._heartbeats = heartbeats
        self._clock = clock
        self.max_age_s = max_age_s
        self._reading = reading
        self._limits = limits
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "hub-worker"
            sys_version = ""

            def _answer(self, with_body: bool) -> None:
                if self.path.split("?", 1)[0] != HEALTH_PATH:
                    code, body = 404, {"status": "not_found"}
                else:
                    code, body = evaluate(
                        outer._heartbeats(),
                        outer._clock(),
                        outer.max_age_s,
                        outer._reading,
                        outer._limits,
                        outer._bq_day,
                        outer._model_limit,
                    )
                data = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if with_body:
                    self.wfile.write(data)

            def do_GET(self) -> None:
                self._answer(True)

            def do_HEAD(self) -> None:
                self._answer(False)

            def log_message(self, format: str, *args: Any) -> None:
                return  # requests are not logged

        return Handler

    def start(self) -> None:
        """Bind and serve in a background thread. Raises OSError when the address cannot be bound."""
        self._server = ThreadingHTTPServer((self.host, self.port), self._handler())
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, name="healthz", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
