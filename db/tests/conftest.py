"""Session setup: one fresh database with the Supabase emulation, every migration and the
fixture world. The server is HUB_TEST_DATABASE_URL when set, otherwise the
project-local Postgres from tools/pgtest."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "pgtest"))

import pgtest  # noqa: E402
from helpers import Api, World, build_world, restore_reference  # noqa: E402


@pytest.fixture(scope="session")
def server() -> str:
    return pgtest.server_url()


@pytest.fixture(scope="session")
def db_name() -> str:
    return f"hub_test_{os.getpid()}"


@pytest.fixture(scope="session")
def db_url(server: str, db_name: str):
    url = pgtest.fresh_hub_database(db_name, server)
    yield url
    pgtest.drop_database(server, db_name)


@pytest.fixture(scope="session")
def world(db_url: str) -> World:
    with psycopg.connect(db_url, autocommit=True) as su:
        with su.transaction():
            return build_world(su)


@pytest.fixture
def su(db_url: str, world: World):
    """Superuser connection for setup and for reading results; never used for access checks."""
    with psycopg.connect(db_url, autocommit=True) as conn:
        yield conn


@pytest.fixture
def conn(db_url: str, world: World):
    """Connection the api calls run on; each call switches to role authenticated or anon."""
    with psycopg.connect(db_url, autocommit=True) as c:
        yield c


@pytest.fixture(autouse=True)
def _clean_counters(request):
    """Rate counters and marks start empty, and program facts and playbook snippets are back to
    the fixture rows, in every test that uses the database."""
    if "world" not in request.fixturenames and "su" not in request.fixturenames:
        yield
        return
    url = request.getfixturevalue("db_url")
    request.getfixturevalue("world")
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("delete from private.rate_counter")
        c.execute("delete from private.promise_mark")
        restore_reference(c)
    yield


@pytest.fixture
def as_user(conn, world: World):
    def make(key: str | None, **claims) -> Api:
        return Api(conn, None if key is None else world.users[key], claims or None)

    return make
