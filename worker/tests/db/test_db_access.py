"""The database layer and the worker role: transactions, timeouts, and least privilege."""

from __future__ import annotations

import psycopg
import pytest
from psycopg import errors

from hub_worker.db import Timeouts, is_transient, transaction


def test_worker_connects_as_its_own_plain_role(wconn):
    user, superuser, bypass = wconn.execute(
        "select current_user, r.rolsuper, r.rolbypassrls from pg_roles r where r.rolname = current_user"
    ).fetchone()
    assert (user, superuser, bypass) == ("hub_worker", False, False)
    memberships = wconn.execute(
        "select count(*) from pg_auth_members m join pg_roles r on r.oid = m.member "
        "where r.rolname = 'hub_worker'"
    ).fetchone()[0]
    assert memberships == 0


def test_transaction_sets_timeouts_for_that_transaction_only(wconn):
    with transaction(wconn, Timeouts(statement_ms=1234, lock_ms=567, idle_in_transaction_ms=8900)):
        got = wconn.execute(
            "select current_setting('statement_timeout'), current_setting('lock_timeout'),"
            " current_setting('idle_in_transaction_session_timeout'), current_setting('search_path')"
        ).fetchone()
    assert got == ("1234ms", "567ms", "8900ms", "")
    after = wconn.execute("select current_setting('statement_timeout')").fetchone()[0]
    assert after != "1234ms"


def test_statement_timeout_cancels_a_slow_statement(wconn):
    with pytest.raises(errors.QueryCanceled), transaction(wconn, Timeouts(statement_ms=200)):
        wconn.execute("select pg_sleep(2)")
    assert not is_transient(errors.QueryCanceled())


def test_failure_rolls_back_everything(wconn, su):
    with pytest.raises(RuntimeError), transaction(wconn):
        wconn.execute("insert into worker.sync_run (lane) values ('facts')")
        raise RuntimeError("boom")
    assert su.execute("select count(*) from private.sync_run").fetchone()[0] == 0


def test_transaction_does_not_nest(wconn):
    with transaction(wconn), pytest.raises(RuntimeError, match="does not nest"), transaction(wconn):
        pass


def test_transaction_needs_autocommit_connection(worker_url):
    with (
        psycopg.connect(worker_url) as conn,
        pytest.raises(RuntimeError, match="autocommit"),
        transaction(conn),
    ):
        pass


@pytest.mark.parametrize(
    "statement",
    [
        "select * from private.lead",
        "select * from private.app_user",
        "select * from app.persona",
        "select api.data_freshness()",
        "select private.current_access()",
    ],
)
def test_worker_cannot_reach_private_app_or_api_directly(wconn, statement):
    with pytest.raises(errors.InsufficientPrivilege), transaction(wconn):
        wconn.execute(statement)


@pytest.mark.parametrize(
    "statement",
    [
        # facts sync never decides analysis state at insert time
        "insert into worker.call (call_id, lead_id, started_at, analysis_state)"
        " values ('C1', 'L1', now(), 'ready')",
        # soft delete only: no deletes of leads, people, calls or aliases
        "delete from worker.lead",
        "delete from worker.person",
        "delete from worker.call",
        "delete from worker.owner_alias",
        # erasure suppression and the calendar are read-only to the worker
        "insert into worker.erasure_suppression (lead_id, requested_by) values ('L1', 'x')",
        "update worker.work_calendar set is_working_day = false",
        # app reference definitions are read-only
        "update worker.persona set name = 'x'",
        # identity columns and keys stay as they are
        "update worker.person set email = 'x@example.test'",
        "update worker.analysis_job set call_id = 'x'",
    ],
)
def test_worker_writes_only_what_it_is_granted(wconn, statement):
    with pytest.raises(errors.InsufficientPrivilege), transaction(wconn):
        wconn.execute(statement)


def test_only_the_pause_flag_is_visible_and_writable(wconn, su):
    with transaction(wconn):
        names = [r[0] for r in wconn.execute("select name from worker.app_flag").fetchall()]
    assert names == []  # maintenance, allowed domain and the rest are invisible
    with pytest.raises(errors.WithCheckOptionViolation), transaction(wconn):
        wconn.execute("insert into worker.app_flag (name, value) values ('maintenance_x', 'true')")
    with transaction(wconn):
        wconn.execute("insert into worker.app_flag (name, value) values ('codex_paused_until', 'null')")
    assert (
        su.execute("select count(*) from private.app_flag where name = 'codex_paused_until'").fetchone()[0]
        == 1
    )


def test_no_other_schema_object_is_granted_to_the_worker(su):
    """hub_worker holds privileges only on views in schema worker (and usage on that schema)."""
    rows = su.execute(
        """select n.nspname, c.relname, c.relkind
             from pg_class c join pg_namespace n on n.oid = c.relnamespace
            where has_table_privilege('hub_worker', c.oid, 'select, insert, update, delete')
              and n.nspname not in ('pg_catalog', 'information_schema')"""
    ).fetchall()
    assert rows and all(schema == "worker" and kind == "v" for schema, _, kind in rows)
    for schema in ("private", "api", "app", "auth"):
        assert not su.execute("select has_schema_privilege('hub_worker', %s, 'usage')", [schema]).fetchone()[
            0
        ]


def test_transient_classification():
    assert is_transient(errors.SerializationFailure())
    assert is_transient(errors.DeadlockDetected())
    assert is_transient(psycopg.OperationalError("connection lost"))
    assert not is_transient(errors.UniqueViolation())
    assert not is_transient(errors.InsufficientPrivilege())
    assert not is_transient(ValueError("x"))
