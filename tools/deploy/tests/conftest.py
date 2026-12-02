"""Fixtures for the deploy tools' tests.

Database tests use the test server (HUB_TEST_DATABASE_URL, else the project-local server of
tools/pgtest) and their own databases, `deploy_tools_<pid>_<n>`, dropped afterwards. They never
stop or reset the server.
"""

from __future__ import annotations

import itertools
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
ROOT = TOOLS.parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT / "tools" / "pgtest"))

import pgtest  # noqa: E402

_counter = itertools.count(1)


def as_url(conninfo: str) -> str:
    """A postgresql:// URL for a libpq conninfo string (the tools read URLs from env files)."""
    from psycopg.conninfo import conninfo_to_dict

    d = conninfo_to_dict(conninfo)
    user = d.get("user") or "postgres"
    password = d.get("password")
    auth = f"{user}:{password}" if password else str(user)
    host = d.get("host") or "127.0.0.1"
    if host == "localhost":
        host = "127.0.0.1"
    return f"postgresql://{auth}@{host}:{d.get('port') or 5432}/{d.get('dbname')}?sslmode=disable"


@pytest.fixture(scope="session")
def server() -> str:
    return pgtest.server_url()


@pytest.fixture
def scratch_db(server: str) -> Iterator[str]:
    """An empty database with the Supabase emulation (no migrations); yields its conninfo."""
    name = f"deploy_tools_{os.getpid()}_{next(_counter)}"
    url = pgtest.create_database(server, name)
    pgtest.bootstrap(url)
    try:
        yield url
    finally:
        pgtest.drop_database(server, name)


@pytest.fixture
def migrated_db(scratch_db: str) -> str:
    """The scratch database with every migration applied by migrate.py."""
    import deploylib
    import migrate

    conn = deploylib.connect(deploylib.parse_db_url(as_url(scratch_db)), [], autocommit=True)
    try:
        migrate.migrate_up(conn, migrate.read_migrations(migrate.DEFAULT_DIR / "migrations"),
                           role=pgtest.MIGRATOR_ROLE, out=lambda *_: None)
    finally:
        conn.close()
    return scratch_db


def write_env(path: Path, values: dict[str, str]) -> Path:
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8", newline="\n")
    return path
