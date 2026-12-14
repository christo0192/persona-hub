"""Database fixtures for the worker's database tests.

One fresh database per test session, built by the repository's Postgres harness
(tools/pgtest: the Supabase emulation and every migration). The server is
HUB_TEST_DATABASE_URL when set (CI: a postgres:17 service), else the project-local server.

Behaviour is always checked through a connection that logs in as `hub_worker`, the worker's own
least-privilege role. The superuser connection (`su`) only builds and inspects fixtures.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from hub_worker.db import connect

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "tools" / "pgtest"))

import pgtest  # noqa: E402

# Test-only password for the cluster-wide hub_worker role (CI uses password authentication).
WORKER_TEST_PASSWORD = "hub-worker-test-only"

# Every table the worker writes, emptied before each test that asks for a clean database.
_RESET = (
    "truncate private.analysis_job, private.transcript_seen, private.india_lead_id, private.sync_run,"
    " private.sync_state, private.erasure_suppression, private.activity_event, private.owner_alias,"
    " private.lead, private.lead_retired, private.person restart identity cascade"
)


def _url_as(url: str, user: str, password: str) -> str:
    params = conninfo_to_dict(url)
    params["user"] = user
    params["password"] = password
    return make_conninfo(**params)


# Modules whose facts runs are run twice: with the dials off (the in-memory and BigQuery sources'
# own default when built in code, the SQL and writes exactly as before) and on (HUB_FACTS_DIALS=on:
# every dial handed over with `kept`, the unconnected ones packed into lead_dial). Their tests are
# not changed for it: what they check about people, leads, calls and activity must hold either way.
DIALS_MODULES = {
    "test_db_facts",
    "test_db_bq_facts",
    "test_db_end_to_end",
    "test_db_service",
    "test_db_analysis_import",
    "test_db_results",
}


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if (
        "facts_dials" in metafunc.fixturenames
        and metafunc.module.__name__.rsplit(".", 1)[-1] in DIALS_MODULES
    ):
        metafunc.parametrize("facts_dials", ["off", "on"], indirect=True)


@pytest.fixture(autouse=True)
def facts_dials(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """`on`: the in-memory and BigQuery facts sources hand over every dial (HUB_FACTS_DIALS=on)
    unless told otherwise. A test that sets the mode itself passes `dials_enabled` or settings
    `dials`: an explicit False stays off, True stays on; only the unset default (None) follows the
    mode."""
    mode = getattr(request, "param", "off")
    if mode == "on":
        from hub_worker.sources.bigquery_facts import BigQueryFactsSource, dials_apply
        from hub_worker.sources.memory import InMemoryFactsSource

        monkeypatch.setattr(
            InMemoryFactsSource,
            "dials",
            property(lambda s: s.dials_enabled is not False and not s.call_keep.keeps_all),
        )
        monkeypatch.setattr(
            BigQueryFactsSource,
            "dials",
            property(lambda s: dials_apply(s.call_keep, s.settings.dials is not False)),
        )
    return mode


@pytest.fixture(scope="session")
def server_url() -> str:
    return pgtest.server_url()


@pytest.fixture(scope="session")
def hub_db(server_url: str) -> Iterator[tuple[str, str]]:
    """(superuser url, hub_worker url) of a fresh database with every migration applied."""
    name = f"worker_test_{os.getpid()}"
    su_url = pgtest.fresh_hub_database(name, server_url)
    with psycopg.connect(su_url, autocommit=True) as su:
        su.execute(sql.SQL("alter role hub_worker password {}").format(sql.Literal(WORKER_TEST_PASSWORD)))
    try:
        yield su_url, _url_as(su_url, "hub_worker", WORKER_TEST_PASSWORD)
    finally:
        pgtest.drop_database(server_url, name)


@pytest.fixture(scope="session")
def worker_url(hub_db: tuple[str, str]) -> str:
    return hub_db[1]


@pytest.fixture
def su(hub_db: tuple[str, str]) -> Iterator[psycopg.Connection]:
    """Superuser connection on a clean database: fixtures and inspection only."""
    with psycopg.connect(hub_db[0], autocommit=True) as conn:
        conn.execute(_RESET)
        conn.execute("delete from private.app_flag where name = 'codex_paused_until'")
        yield conn


@pytest.fixture
def wconn(su: psycopg.Connection, worker_url: str) -> Iterator[psycopg.Connection]:
    """A worker connection (role hub_worker), the way the worker itself connects."""
    conn = connect(worker_url, application_name="hub-worker-test")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def new_wconn(su: psycopg.Connection, worker_url: str) -> Iterator:
    """Factory for extra worker connections, closed at the end of the test."""
    opened: list[psycopg.Connection] = []

    def make() -> psycopg.Connection:
        conn = connect(worker_url, application_name="hub-worker-test")
        opened.append(conn)
        return conn

    yield make
    for conn in opened:
        conn.close()
