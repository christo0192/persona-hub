"""BigQuery settings. Table names and the credentials path come from the environment (or an
untracked file under worker/private that sets it); none is in the repository."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from hub_worker.config import ConfigError, _get, _int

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
