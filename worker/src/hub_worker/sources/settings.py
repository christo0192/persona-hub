"""BigQuery settings. Table names and the credentials path come from the environment (or an
untracked file under worker/private that sets it); none is in the repository."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from hub_worker.config import ConfigError, _get, _int
from hub_worker.sources.facts import CALL_KEEP_MIN_MS_DEFAULT, CALLS_KEEP_MODES, CallKeep

# project.dataset.table, as BigQuery spells a fully qualified table. Checked strictly because a
# table name cannot be a query parameter in BigQuery and must sit in the SQL text.
_TABLE_RE = re.compile(r"[a-z][a-z0-9-]{4,61}[a-z0-9]\.[A-Za-z0-9_]{1,1024}\.[A-Za-z0-9_]{1,1024}")
_PROJECT_RE = re.compile(r"[a-z][a-z0-9-]{4,61}[a-z0-9]")
_LOCATION_RE = re.compile(r"[A-Za-z0-9-]{2,40}")


@dataclass(frozen=True)
class BigQuerySettings:
    project: str
    transcript_table: str
    credentials_path: Path | None
    location: str
    # every query carries this cap and is refused by the dry run when it would scan more (4.7)
    max_bytes_billed: int


def checked_table(name: str, variable: str = "table") -> str:
    if not _TABLE_RE.fullmatch(name):
        raise ConfigError(f"{variable} must be project.dataset.table (letters, digits, - and _ only)")
    return name


def load_bigquery_settings(env: Mapping[str, str] | None = None) -> BigQuerySettings:
    env = os.environ if env is None else env
    project = _get(env, "HUB_BQ_PROJECT", None)
    if not project or not _PROJECT_RE.fullmatch(project):
        raise ConfigError("HUB_BQ_PROJECT must be set to a BigQuery project id")
    table = _get(env, "HUB_BQ_TRANSCRIPT_TABLE", None)
    if not table:
        raise ConfigError("HUB_BQ_TRANSCRIPT_TABLE must be set (project.dataset.table)")
    creds_raw = _get(env, "HUB_BQ_CREDENTIALS", None)
    creds = Path(creds_raw).expanduser() if creds_raw else None
    if creds is not None and not creds.is_file():
        raise ConfigError("HUB_BQ_CREDENTIALS must name an existing service-account key file")
    location = _get(env, "HUB_BQ_LOCATION", "US") or "US"
    if not _LOCATION_RE.fullmatch(location):
        raise ConfigError("HUB_BQ_LOCATION must be a BigQuery location such as US")
    return BigQuerySettings(
        project=project,
        transcript_table=checked_table(table, "HUB_BQ_TRANSCRIPT_TABLE"),
        credentials_path=creds,
        location=location,
        max_bytes_billed=_int(env, "HUB_BQ_MAX_BYTES_BILLED", 1_000_000_000, 10_000_000, 20_000_000_000),
    )


@dataclass(frozen=True)
class BigQueryConnection:
    """Where queries run: the project that runs (and pays for) them, the key and the location."""

    project: str
    credentials_path: Path | None
    location: str


def load_bq_connection(env: Mapping[str, str] | None = None) -> BigQueryConnection:
    """The connection settings alone (the facts source and the data checks need no transcript
    table setting of their own)."""
    env = os.environ if env is None else env
    project = _get(env, "HUB_BQ_PROJECT", None)
    if not project or not _PROJECT_RE.fullmatch(project):
        raise ConfigError("HUB_BQ_PROJECT must be set to a BigQuery project id")
    creds_raw = _get(env, "HUB_BQ_CREDENTIALS", None)
    creds = Path(creds_raw).expanduser() if creds_raw else None
    if creds is not None and not creds.is_file():
        raise ConfigError("HUB_BQ_CREDENTIALS must name an existing service-account key file")
    location = _get(env, "HUB_BQ_LOCATION", "US") or "US"
    if not _LOCATION_RE.fullmatch(location):
        raise ConfigError("HUB_BQ_LOCATION must be a BigQuery location such as US")
    return BigQueryConnection(project, creds, location)


# The long-running worker's facts source has a per-day allowance instead of a per-process total:
# the process runs all day, so a per-process total would stop the scheduled sync after a handful
# of runs. Only the facts source counts against it (the transcript source has its own per-query
# cap, HUB_BQ_MAX_BYTES_BILLED, and no daily allowance). The count lives in the process, so a
# restart starts it again at zero. Sizing of this default, for the default schedule (HUB_FACTS_AT
# unset): at most 15 facts runs a day (on the hour from 08:00 to 21:00 IST, 14 runs, plus one
# catch-up run at start), and a facts run scans about 2.5 GB, so a day's designed scan is about
# 15 x 2.5 = 37.5 GB. Three times that, rounded down to 110 GB, leaves room for retries and a
# restart while still stopping a view that suddenly scans far more on the same day. A schedule
# with fewer HUB_FACTS_AT times should lower it the same way: (times + 1) x 2.5 GB x 3.
DAY_MAX_BYTES_DEFAULT = 110_000_000_000


@dataclass(frozen=True)
class FactsQuerySettings:
    # design 4.7: every facts query is capped (5 GB)
    max_bytes_per_query: int = 5_000_000_000
    # one-shot commands (the data checks, the facts backfill): the total of one process
    max_bytes_total: int = 20_000_000_000
    # the long-running worker: the total of one calendar day (IST), see DAY_MAX_BYTES_DEFAULT
    max_bytes_day: int = DAY_MAX_BYTES_DEFAULT
    # design 4.4 and A4: the working set is leads whose latest cycle started in the last 6 months
    # (or that were dialled or sold in that time); calls(None) reads the same window
    working_months: int = 6
    # design 4.4 step 4: activity(None) reads 90 days
    activity_backfill_days: int = 90
    # which calls get a row (sources.facts.CallKeep): `talked` keeps calls that connected,
    # connected for 3 minutes, or lasted at least call_keep_min_ms; `all` keeps every dial
    calls_keep: str = "talked"
    call_keep_min_ms: int = CALL_KEEP_MIN_MS_DEFAULT

    @property
    def call_keep(self) -> CallKeep:
        return CallKeep(self.calls_keep, self.call_keep_min_ms)


# A call long enough to qualify a lead (HUB_QUALIFY_MS, 5 minutes by default) must always be kept,
# so the minimum duration of a kept call may not be above it (and never above 5 minutes).
CALL_KEEP_MIN_MS_MAX = 300_000


def load_facts_query_settings(env: Mapping[str, str] | None = None) -> FactsQuerySettings:
    env = os.environ if env is None else env
    mode = (_get(env, "HUB_FACTS_CALLS_KEEP", "talked") or "talked").lower()
    if mode not in CALLS_KEEP_MODES:
        raise ConfigError(f"HUB_FACTS_CALLS_KEEP must be one of {', '.join(CALLS_KEEP_MODES)}, got {mode!r}")
    min_ms = _int(env, "HUB_FACTS_CALL_KEEP_MIN_MS", CALL_KEEP_MIN_MS_DEFAULT, 0, CALL_KEEP_MIN_MS_MAX)
    qualify_ms = _int(env, "HUB_QUALIFY_MS", 300_000, 1, 3_600_000)
    if min_ms > qualify_ms:
        raise ConfigError(
            f"HUB_FACTS_CALL_KEEP_MIN_MS ({min_ms}) may not be above HUB_QUALIFY_MS ({qualify_ms}): a call "
            "long enough to qualify a lead must always be kept"
        )
    return FactsQuerySettings(
        max_bytes_per_query=_int(env, "HUB_BQ_FACTS_MAX_BYTES", 5_000_000_000, 10_000_000, 5_000_000_000),
        max_bytes_total=_int(env, "HUB_BQ_TOTAL_MAX_BYTES", 20_000_000_000, 10_000_000, 500_000_000_000),
        max_bytes_day=_int(env, "HUB_BQ_DAY_MAX_BYTES", DAY_MAX_BYTES_DEFAULT, 10_000_000, 500_000_000_000),
        working_months=_int(env, "HUB_FACTS_WORKING_MONTHS", 6, 1, 36),
        activity_backfill_days=_int(env, "HUB_FACTS_ACTIVITY_BACKFILL_D", 90, 1, 730),
        calls_keep=mode,
        call_keep_min_ms=min_ms,
    )
