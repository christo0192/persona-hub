"""Typed settings read from the environment.

Every setting has one environment variable. Invalid values fail at start-up with the variable
named, never later in a job. Secrets for the database and BigQuery are added with the code that
needs them.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import time
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hub_worker.chat.settings import ChatSettings

WORKER_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PRIVATE_DIR = WORKER_ROOT / "private"

EFFORTS = ("minimal", "low", "medium", "high", "xhigh")

# HUB_ACCESS_LOG_KEEP_DAYS: the bounds worker.prune_retention(integer) enforces as well
ACCESS_LOG_KEEP_DAYS_MIN = 14
ACCESS_LOG_KEEP_DAYS_MAX = 365

# The only environment variables the model CLI's process receives (besides the names an operator
# adds with HUB_CODEX_ENV_PASS): what it needs to start and to find its own login. Transcripts
# are untrusted text handed to an agentic CLI, so nothing of the worker's own (connection
# strings, key paths, the log salt) may reach it.
CHILD_ENV_BASE = (
    "PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "COMSPEC", "PATHEXT",
    "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "TZ", "CODEX_HOME",
)  # fmt: skip
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# a time of day, HH:MM (an hour of one digit is accepted, as for the working window)
_CLOCK = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
# names that are, or may hold, the worker's own settings or secrets: never passed to the CLI
_REFUSED_PREFIXES = ("HUB_", "PG", "GOOGLE_", "GCLOUD", "CLOUDSDK_", "SUPABASE", "DATABASE", "BIGQUERY")
_REFUSED_PARTS = ("PASSWORD", "PASSWD", "SECRET", "CREDENTIAL", "SALT", "DSN", "CONNECTION")


def refused_env_name(name: str) -> bool:
    """True for a name that must never reach the model CLI's process."""
    upper = name.upper()
    return upper.startswith(_REFUSED_PREFIXES) or any(part in upper for part in _REFUSED_PARTS)


class ConfigError(ValueError):
    """A setting is missing or has an invalid value."""


@dataclass(frozen=True)
class Settings:
    # private content (prompt, taxonomy, rule tables, status map, masking word lists)
    private_dir: Path
    # model command line
    codex_bin: str
    codex_bin_args: tuple[str, ...]
    model: str
    effort: str
    codex_timeout_s: float
    codex_max_attempts: int
    codex_backoff_s: tuple[float, ...]
    codex_version_pin: str | None
    # extra environment variable names passed to the model CLI (see CHILD_ENV_BASE)
    codex_env_pass: tuple[str, ...]
    # health check (design 7.9 and review note N2)
    health_fresh_s: float
    # extraction
    prompt_version: str
    batch_max_calls: int
    # masking
    mask_require_ner: bool
    spacy_model: str
    # to-do rules (design 5.6; owner decision O9 may change them)
    promise_default_workdays: int
    going_quiet_days: int
    # logging
    log_level: str
    log_salt: str | None
    # analysis pipeline (design 7.4, 7.11, 7.12)
    min_transcript_chars: int
    analysis_max_attempts: int
    item_method: str
    # process: working hours in IST (design 7.12), drain on stop, health endpoint
    work_start: time
    work_stop: time
    drain_timeout_s: float
    heartbeat_stale_s: float
    health_host: str
    health_port: int
    # /healthz warnings the cron alerts on (design 4.7); they never make /healthz fail. The facts
    # limit is derived from the facts times when HUB_HEALTH_FACTS_MAX_AGE_S is unset
    # (`facts_max_age_for`): 7200 for the hourly schedule
    health_facts_max_age_s: float = 7200.0
    health_queue_max_wait_s: float = 1800.0
    # design 7.8: today's quote pass rate under this warns, once this many calls were read
    health_quote_pass_min: float = 0.97
    health_quote_min_calls: int = 20
    # design 10.1: more lead opens than this by one user in the last hour warns
    health_lead_opens_max: int = 200
    # the nightly prune deletes access-log rows older than this many days (worker.prune_retention,
    # which refuses anything outside 14 to 365 so a typo cannot wipe the log)
    access_log_keep_days: int = 90
    # HUB_FACTS_AT: the local (IST) times of the facts sync, sorted; empty: every full hour inside
    # the working window (`facts_times` resolves it)
    facts_at: tuple[time, ...] = ()
    # the floor under the model subscription's WEEKLY limit (model_limit): no model call while
    # this percentage or less of it is left; 0 = off. Readings at most this many seconds and this
    # many model calls old
    model_floor_pct: float = 0.0
    model_limit_check_s: float = 300.0
    model_limit_check_runs: int = 8
    # the lead chat (HUB_CHAT and HUB_CHAT_*, hub_worker.chat.settings); None (settings built in
    # code): chat off with its defaults
    chat: ChatSettings | None = None

    @property
    def codex_command(self) -> tuple[str, ...]:
        """The executable and any leading arguments, before the `exec` arguments."""
        return (self.codex_bin, *self.codex_bin_args)


# ------------------------------------------------------------------ the facts sync's times
# The hourly schedule warns `facts_stale` after 2 hours: its 1-hour gap plus this grace. Other
# schedules keep the grace and widen the gap (`facts_max_age_for`).
FACTS_STALE_GRACE_S = 3600.0


def hourly_times(start: time, stop: time) -> tuple[time, ...]:
    """Every full hour inside the window (design 7.12: 08:00 to 21:00 for 08:00 to 22:00)."""
    return tuple(time(h, 0) for h in range(24) if start <= time(h, 0) < stop)


def facts_times(settings: Settings) -> tuple[time, ...]:
    """The facts sync's times: HUB_FACTS_AT, or every full hour inside the working window."""
    return settings.facts_at or hourly_times(settings.work_start, settings.work_stop)


def _seconds(t: time) -> int:
    return t.hour * 3600 + t.minute * 60


def longest_facts_gap_s(times: tuple[time, ...], start: time, stop: time) -> float:
    """The longest stretch of the working window without a facts time: between two consecutive
    times, from the window's start to the first time, or from the last time to the stop."""
    marks = [_seconds(start), *sorted(_seconds(t) for t in times), _seconds(stop)]
    return float(max(b - a for a, b in pairwise(marks)))


def facts_max_age_for(times: tuple[time, ...], start: time, stop: time) -> float:
    """The `facts_stale` limit for these times: the longest gap plus one hour (7200 hourly)."""
    return longest_facts_gap_s(times, start, stop) + FACTS_STALE_GRACE_S


def _hhmm(t: time) -> str:
    return t.strftime("%H:%M")


def _facts_at(env: Mapping[str, str], name: str, start: time, stop: time) -> tuple[time, ...]:
    """HUB_FACTS_AT: comma-separated times HH:MM, each inside the working window, none twice, in
    any order (returned sorted). Unset or blank: () (every full hour)."""
    raw = _get(env, name, None)
    if raw is None:
        return ()
    items = [x.strip() for x in raw.split(",")]
    if not any(items):
        raise ConfigError(f"{name} must list at least one time of day as HH:MM, got {raw!r}")
    if not all(items):
        raise ConfigError(f"{name} has an empty item; give times as HH:MM separated by commas, got {raw!r}")
    times: list[time] = []
    for item in items:
        m = _CLOCK.fullmatch(item)
        if not m:
            raise ConfigError(f"{name}: {item!r} is not a time of day as HH:MM (00:00 to 23:59)")
        times.append(time(int(m.group(1)), int(m.group(2))))
    twice = sorted({t for t in times if times.count(t) > 1})
    if twice:
        raise ConfigError(f"{name} lists {', '.join(_hhmm(t) for t in twice)} more than once")
    outside = sorted(t for t in times if not start <= t < stop)
    if outside:
        raise ConfigError(
            f"{name}: {', '.join(_hhmm(t) for t in outside)} outside the working window "
            f"{_hhmm(start)} to {_hhmm(stop)} (HUB_WORK_START to HUB_WORK_STOP; a time must be at or "
            "after the start and before the stop)"
        )
    return tuple(sorted(times))


def _facts_max_age(env: Mapping[str, str], name: str, times: tuple[time, ...], start: time,
                   stop: time) -> float:  # fmt: skip
    """HUB_HEALTH_FACTS_MAX_AGE_S when set (it must be longer than the longest gap between facts
    times, or `facts_stale` would warn between every two runs); else derived from the times."""
    gap = longest_facts_gap_s(times, start, stop)
    if _get(env, name, None) is None:
        return gap + FACTS_STALE_GRACE_S
    value = _float(env, name, 7200.0, 600.0, 86400.0)
    if value <= gap:
        raise ConfigError(
            f"{name} ({value:g} s) must be longer than the longest gap between facts times "
            f"({gap:g} s), or facts_stale would warn between every two runs; leave it unset to use "
            f"{gap + FACTS_STALE_GRACE_S:g} s (the gap plus one hour)"
        )
    return value


def _get(env: Mapping[str, str], name: str, default: str | None) -> str | None:
    value = env.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _int(env: Mapping[str, str], name: str, default: int, lo: int, hi: int) -> int:
    raw = _get(env, name, str(default))
    try:
        value = int(raw)  # type: ignore[arg-type]
    except ValueError as e:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from e
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}, got {value}")
    return value


def _float(env: Mapping[str, str], name: str, default: float, lo: float, hi: float) -> float:
    raw = _get(env, name, str(default))
    try:
        value = float(raw)  # type: ignore[arg-type]
    except ValueError as e:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from e
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}, got {value}")
    return value


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _get(env, name, None)
    if raw is None:
        return default
    low = raw.lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _backoff(env: Mapping[str, str], name: str, default: str) -> tuple[float, ...]:
    raw = _get(env, name, default) or ""
    try:
        values = tuple(float(x) for x in raw.split(",") if x.strip())
    except ValueError as e:
        raise ConfigError(f"{name} must be comma-separated seconds, got {raw!r}") from e
    if not values or any(v < 0 or v > 3600 for v in values):
        raise ConfigError(f"{name} must hold one or more values from 0 to 3600 seconds, got {raw!r}")
    return values


def _clock_time(env: Mapping[str, str], name: str, default: str) -> time:
    raw = _get(env, name, default) or default
    m = _CLOCK.fullmatch(raw)
    if not m:
        raise ConfigError(f"{name} must be a time of day as HH:MM, got {raw!r}")
    return time(int(m.group(1)), int(m.group(2)))


def default_codex_bin() -> str:
    return "codex.cmd" if os.name == "nt" else "codex"


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Read settings from `env` (default: the process environment)."""
    env = os.environ if env is None else env

    private_raw = _get(env, "HUB_PRIVATE_DIR", None)
    private_dir = Path(private_raw).expanduser().resolve() if private_raw else DEFAULT_PRIVATE_DIR

    effort = (_get(env, "HUB_MODEL_EFFORT", "low") or "").lower()
    if effort not in EFFORTS:
        raise ConfigError(f"HUB_MODEL_EFFORT must be one of {', '.join(EFFORTS)}, got {effort!r}")

    model = _get(env, "HUB_MODEL", "gpt-5.6-luna") or ""
    if not model or any(c.isspace() for c in model):
        raise ConfigError(f"HUB_MODEL must be a single model name, got {model!r}")

    log_level = (_get(env, "HUB_LOG_LEVEL", "INFO") or "").upper()
    if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ConfigError(f"HUB_LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR, got {log_level!r}")

    item_method = _get(env, "HUB_ITEM_METHOD", "v6_call_low_luna") or ""
    if not re.fullmatch(r"[a-z0-9_]{1,64}", item_method):
        raise ConfigError(f"HUB_ITEM_METHOD must be 1 to 64 of a-z, 0-9 and _, got {item_method!r}")

    work_start = _clock_time(env, "HUB_WORK_START", "08:00")
    work_stop = _clock_time(env, "HUB_WORK_STOP", "22:00")
    if not work_start < work_stop:
        raise ConfigError(f"HUB_WORK_STOP must be after HUB_WORK_START, got {work_start} and {work_stop}")
    facts_at = _facts_at(env, "HUB_FACTS_AT", work_start, work_stop)
    facts_max_age_s = _facts_max_age(
        env, "HUB_HEALTH_FACTS_MAX_AGE_S", facts_at or hourly_times(work_start, work_stop), work_start,
        work_stop,
    )  # fmt: skip

    health_host = _get(env, "HUB_HEALTH_HOST", "127.0.0.1") or "127.0.0.1"
    if any(c.isspace() for c in health_host):
        raise ConfigError(f"HUB_HEALTH_HOST must be one address, got {health_host!r}")

    try:
        bin_args = tuple(shlex.split(_get(env, "HUB_CODEX_BIN_ARGS", "") or "", posix=True))
    except ValueError as e:
        raise ConfigError(f"HUB_CODEX_BIN_ARGS could not be split: {e}") from e

    env_pass = tuple(n.strip() for n in (_get(env, "HUB_CODEX_ENV_PASS", "") or "").split(",") if n.strip())
    bad_names = [n for n in env_pass if not _ENV_NAME.fullmatch(n)]
    if bad_names:
        raise ConfigError(f"HUB_CODEX_ENV_PASS holds names that are not variable names: {bad_names}")
    refused = [n for n in env_pass if refused_env_name(n)]
    if refused:
        raise ConfigError(
            "HUB_CODEX_ENV_PASS may not pass the worker's own settings or secrets to the model CLI: "
            f"{refused}"
        )

    settings = Settings(
        private_dir=private_dir,
        codex_bin=_get(env, "HUB_CODEX_BIN", default_codex_bin()) or default_codex_bin(),
        codex_bin_args=bin_args,
        model=model,
        effort=effort,
        # design 4.7: a single model call is cancelled after 5 minutes
        codex_timeout_s=_float(env, "HUB_CODEX_TIMEOUT_S", 300.0, 1.0, 3600.0),
        codex_max_attempts=_int(env, "HUB_CODEX_MAX_ATTEMPTS", 2, 1, 5),
        codex_backoff_s=_backoff(env, "HUB_CODEX_BACKOFF_S", "10,30"),
        codex_version_pin=_get(env, "HUB_CODEX_VERSION_PIN", None),
        codex_env_pass=env_pass,
        health_fresh_s=_float(env, "HUB_HEALTH_FRESH_S", 900.0, 60.0, 86400.0),
        # extraction.prompt.PROMPT_VERSION (not imported: that module imports this one)
        prompt_version=_get(env, "HUB_PROMPT_VERSION", "v6.2") or "v6.2",
        batch_max_calls=_int(env, "HUB_BATCH_MAX_CALLS", 3, 1, 3),
        mask_require_ner=_bool(env, "HUB_MASK_REQUIRE_NER", True),
        spacy_model=_get(env, "HUB_SPACY_MODEL", "en_core_web_sm") or "en_core_web_sm",
        promise_default_workdays=_int(env, "HUB_PROMISE_DEFAULT_WORKDAYS", 2, 0, 30),
        going_quiet_days=_int(env, "HUB_GOING_QUIET_DAYS", 3, 1, 60),
        log_level=log_level,
        log_salt=_get(env, "HUB_LOG_SALT", None),
        # design 7.4: a call is read when its transcript holds at least 300 characters
        min_transcript_chars=_int(env, "HUB_MIN_TRANSCRIPT_CHARS", 300, 1, 100_000),
        # design 7.12: after 3 attempts a job becomes failed
        analysis_max_attempts=_int(env, "HUB_ANALYSIS_MAX_ATTEMPTS", 3, 1, 20),
        item_method=item_method,
        work_start=work_start,
        work_stop=work_stop,
        # design 7.12: fly sends SIGTERM with kill_timeout 90 s; in-flight work gets 75 s
        drain_timeout_s=_float(env, "HUB_DRAIN_TIMEOUT_S", 75.0, 0.0, 600.0),
        # design 7.12: /healthz fails when a loop's heartbeat is older than 2 minutes
        heartbeat_stale_s=_float(env, "HUB_HEARTBEAT_STALE_S", 120.0, 5.0, 3600.0),
        health_host=health_host,
        health_port=_int(env, "HUB_HEALTH_PORT", 8080, 0, 65535),
        # design 4.7: alert when no facts run succeeded in 2 hours (hourly; for other HUB_FACTS_AT
        # times the longest gap between them plus one hour), or a call waited over 30 minutes
        health_facts_max_age_s=facts_max_age_s,
        health_queue_max_wait_s=_float(env, "HUB_HEALTH_QUEUE_MAX_WAIT_S", 1800.0, 60.0, 86400.0),
        # design 7.8: alert if the daily quote pass rate is under 97%; a minimum sample of calls
        # so a handful of calls early in the day cannot alert
        health_quote_pass_min=_float(env, "HUB_HEALTH_QUOTE_PASS_MIN", 0.97, 0.5, 1.0),
        health_quote_min_calls=_int(env, "HUB_HEALTH_QUOTE_MIN_CALLS", 20, 1, 100_000),
        # design 10.1: alert on more than 200 lead opens in an hour by one person
        health_lead_opens_max=_int(env, "HUB_HEALTH_LEAD_OPENS_MAX", 200, 1, 100_000),
        # the database function refuses the same range (20261205001100_retention_days)
        access_log_keep_days=_int(
            env, "HUB_ACCESS_LOG_KEEP_DAYS", 90, ACCESS_LOG_KEEP_DAYS_MIN, ACCESS_LOG_KEEP_DAYS_MAX
        ),
        facts_at=facts_at,
        # owner's rule: the worker uses the subscription only while at least this share of its
        # weekly limit is left (production 33: a floor of 30 plus 3 points for calls in flight)
        model_floor_pct=_float(env, "HUB_MODEL_WEEKLY_MIN_LEFT_PCT", 0.0, 0.0, 100.0),
        model_limit_check_s=_float(env, "HUB_MODEL_LIMIT_CHECK_S", 300.0, 30.0, 3600.0),
        model_limit_check_runs=_int(env, "HUB_MODEL_LIMIT_CHECK_RUNS", 8, 1, 1000),
    )
    # imported here: the chat settings read their values with this module's helpers
    from hub_worker.chat.settings import load_chat_settings

    return replace(settings, chat=load_chat_settings(env, settings))
