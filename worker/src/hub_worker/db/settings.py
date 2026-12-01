"""Database settings, read from the environment the same way as `hub_worker.config`.

Connection strings are secrets: they are read here and never logged. The worker uses two:

- HUB_DATABASE_URL: the pooled connection (Supavisor transaction mode, design 5.5) for every
  read and write. Nothing in the worker relies on session state across transactions on it.
- HUB_DATABASE_SESSION_URL: a direct, session-mode connection used only to hold the
  single-instance advisory lock (design 7.12). Defaults to HUB_DATABASE_URL, which is right
  for a plain Postgres but not for a transaction-mode pooler.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from hub_worker.config import ConfigError, _float, _get, _int


@dataclass(frozen=True)
class DbSettings:
    database_url: str
    session_url: str
    application_name: str
    connect_timeout_s: int
    # per transaction (set with set_config(..., true), so they hold on a transaction pooler too)
    statement_timeout_ms: int
    lock_timeout_ms: int
    idle_in_transaction_timeout_ms: int
    # the facts run writes in larger statements (design 4.7: a run is cancelled after 30 minutes)
    facts_statement_timeout_ms: int
    # analysis job leases (design 7.12)
    job_lease_s: float

    def __repr__(self) -> str:  # never print the connection strings
        return (
            f"DbSettings(application_name={self.application_name!r}, "
            f"statement_timeout_ms={self.statement_timeout_ms}, job_lease_s={self.job_lease_s})"
        )


def load_db_settings(env: Mapping[str, str] | None = None) -> DbSettings:
    env = os.environ if env is None else env
    url = _get(env, "HUB_DATABASE_URL", None)
    if not url:
        raise ConfigError("HUB_DATABASE_URL must be set")
    session_url = _get(env, "HUB_DATABASE_SESSION_URL", url) or url
    app_name = _get(env, "HUB_DB_APPLICATION_NAME", "hub-worker") or "hub-worker"
    if len(app_name) > 60 or not app_name.isprintable():
        raise ConfigError("HUB_DB_APPLICATION_NAME must be at most 60 printable characters")
    return DbSettings(
        database_url=url,
        session_url=session_url,
        application_name=app_name,
        connect_timeout_s=_int(env, "HUB_DB_CONNECT_TIMEOUT_S", 10, 1, 120),
        statement_timeout_ms=_int(env, "HUB_DB_STATEMENT_TIMEOUT_MS", 30_000, 100, 600_000),
        lock_timeout_ms=_int(env, "HUB_DB_LOCK_TIMEOUT_MS", 10_000, 100, 600_000),
        idle_in_transaction_timeout_ms=_int(env, "HUB_DB_IDLE_TX_TIMEOUT_MS", 300_000, 1_000, 3_600_000),
        facts_statement_timeout_ms=_int(env, "HUB_DB_FACTS_STATEMENT_TIMEOUT_MS", 300_000, 1_000, 1_800_000),
        job_lease_s=_float(env, "HUB_JOB_LEASE_S", 300.0, 1.0, 3600.0),
    )
