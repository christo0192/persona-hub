"""The access-log retention as a parameter of the nightly prune (migration
20261205001100_retention_days): one function only (no zero-argument signature left beside it), a
call without an argument keeps 90 days as before, the days are bounded to 14 to 365 so a typo
cannot wipe the log, and only hub_worker may execute it."""

from __future__ import annotations

import psycopg
import pytest

from helpers import ApiError

API_ROLES = ("anon", "authenticated", "service_role")


def prune_as_worker(su: psycopg.Connection, args: str, ages_days: tuple[int, ...]) -> tuple[dict, int]:
    """Fill the access log with one row per age, run the prune as hub_worker with `args`, and
    return its counts and the rows left. Rolled back."""
    with su.transaction(force_rollback=True):
        su.execute("delete from private.access_log")
        for days in ages_days:
            su.execute(
                "insert into private.access_log (user_id, action, at)"
                " values (null, 'list', now() - make_interval(days => %s))",
                [days],
            )
        su.execute("set local role hub_worker")
        counts = su.execute(f"select worker.prune_retention({args})").fetchone()[0]
        su.execute("reset role")
        left = su.execute("select count(*) from private.access_log").fetchone()[0]
    return counts, left


def test_one_function_with_the_days_as_its_argument(su):
    rows = su.execute(
        """select p.oid::regprocedure::text, p.pronargdefaults, pg_get_userbyid(p.proowner), p.prosecdef,
                  p.proconfig
             from pg_proc p join pg_namespace n on n.oid = p.pronamespace
            where n.nspname = 'worker' and p.proname = 'prune_retention'"""
    ).fetchall()
    assert rows == [("worker.prune_retention(integer)", 1, "hub_api", True, ['search_path=""'])]


def test_without_an_argument_the_log_keeps_90_days_as_before(su):
    counts, left = prune_as_worker(su, "", (91, 89))
    assert counts["access_log"] == 1 and left == 1
    assert set(counts) == {"rate_counter", "access_log", "lead_insight_history", "quality_audit"}


@pytest.mark.parametrize(
    ("days", "ages", "deleted"),
    [
        (14, (15, 13), 1),  # the shortest allowed
        (30, (31, 29, 15), 1),
        (90, (91, 89), 1),
        (365, (366, 364), 1),  # the longest allowed
    ],
)
def test_the_days_decide_which_rows_go(su, days, ages, deleted):
    counts, left = prune_as_worker(su, str(days), ages)
    assert counts["access_log"] == deleted and left == len(ages) - deleted


@pytest.mark.parametrize("bad", ["13", "0", "-1", "366", "100000", "null"])
def test_days_outside_14_to_365_are_refused_and_nothing_is_deleted(su, bad):
    with su.transaction(force_rollback=True):
        su.execute("delete from private.access_log")
        su.execute(
            "insert into private.access_log (user_id, action, at) values (null, 'list', now() - interval '400 days')"
        )
        su.execute("set local role hub_worker")
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            with su.transaction():
                su.execute(f"select worker.prune_retention({bad}::integer)")
        su.execute("reset role")
        assert su.execute("select count(*) from private.access_log").fetchone()[0] == 1


def test_only_the_worker_may_execute_it(su):
    oid = su.execute("select 'worker.prune_retention(integer)'::regprocedure::oid").fetchone()[0]
    public = su.execute(
        "select count(*) from aclexplode((select proacl from pg_proc where oid = %s)) a where a.grantee = 0", [oid]
    ).fetchone()[0]
    assert public == 0
    for role in API_ROLES:
        assert not su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0], role
    assert su.execute("select has_function_privilege('hub_worker', %s, 'execute')", [oid]).fetchone()[0]


def test_call_no_is_documented_as_the_rank_among_stored_calls(su):
    text = su.execute(
        "select col_description('private.call'::regclass, a.attnum) from pg_attribute a"
        " where a.attrelid = 'private.call'::regclass and a.attname = 'call_no'"
    ).fetchone()[0]
    assert "STORED" in text and "HUB_FACTS_CALLS_KEEP" in text


@pytest.mark.parametrize("call", ["worker.prune_retention()", "worker.prune_retention(30)"])
@pytest.mark.parametrize("key", [None, "admin", "pa_a1"])
def test_no_web_role_can_run_it(as_user, call, key):
    with pytest.raises(ApiError) as info:
        as_user(key).query(f"select {call}")
    assert info.value.sqlstate == "42501"
