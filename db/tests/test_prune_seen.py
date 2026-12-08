"""The nightly prune of the seen-transcript record (migration 20261211001800_prune_seen): one
function, worker.prune_seen(integer), security definer as hub_api with an empty search path,
executable by hub_worker only; its keep days bounded to 30 to 500; and the down file, which drops
it and nothing else. The worker's tests (worker/tests/db/test_db_poller_sweep.py) cover what it
deletes. Every row is invented; every change runs in a rolled-back transaction."""

from __future__ import annotations

import psycopg
import pytest

from helpers import ROOT, ApiError

NEW = "20261211001800_prune_seen.sql"
UP = ROOT / "supabase" / "migrations" / NEW
DOWN = ROOT / "supabase" / "migrations_down" / NEW
API_ROLES = ("anon", "authenticated", "service_role")


def catalog(su: psycopg.Connection) -> list[tuple]:
    return su.execute(
        """select p.oid::regprocedure::text, p.pronargdefaults, pg_get_userbyid(p.proowner), p.prosecdef,
                  p.proconfig, p.provolatile
             from pg_proc p join pg_namespace n on n.oid = p.pronamespace
            where n.nspname = 'worker' and p.proname = 'prune_seen'"""
    ).fetchall()


def test_one_function_as_hub_api_with_an_empty_search_path(su):
    assert catalog(su) == [("worker.prune_seen(integer)", 0, "hub_api", True, ['search_path=""'], "v")]


def test_only_the_worker_may_execute_it(su):
    oid = su.execute("select 'worker.prune_seen(integer)'::regprocedure::oid").fetchone()[0]
    public = su.execute(
        "select count(*) from aclexplode((select proacl from pg_proc where oid = %s)) a where a.grantee = 0", [oid]
    ).fetchone()[0]
    assert public == 0
    for role in API_ROLES:
        assert not su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0], role
    assert su.execute("select has_function_privilege('hub_worker', %s, 'execute')", [oid]).fetchone()[0]


@pytest.mark.parametrize("key", [None, "admin", "pa_a1"])
def test_no_web_role_can_run_it(as_user, key):
    with pytest.raises(ApiError) as info:
        as_user(key).query("select worker.prune_seen(75)")
    assert info.value.sqlstate == "42501"


@pytest.mark.parametrize("bad", ["29", "501", "null"])
def test_keep_days_outside_30_to_500_are_refused(su, bad):
    with su.transaction(force_rollback=True):
        su.execute("set local role hub_worker")
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            with su.transaction():
                su.execute(f"select worker.prune_seen({bad}::integer)")


def test_it_deletes_only_what_it_should_as_the_worker(su):
    with su.transaction(force_rollback=True):
        su.execute("delete from private.transcript_seen where call_id like 'PS-%'")
        su.execute(
            """insert into private.transcript_seen (call_id, transcript_id, hubspot_id, first_seen_at, state,
                                                     reason, closed_at, source_call_at)
               values ('PS-1', 't1', 'LPS', now() - interval '3 days', 'closed', 'call_not_loaded',
                       now() - interval '2 days', now() - interval '3 days'),
                      ('PS-2', 't1', 'LPS', now() - interval '80 days', 'closed', 'superseded',
                       now() - interval '79 days', now() - interval '80 days'),
                      ('PS-3', 't1', 'LPS', now() - interval '80 days', 'pending_lead', 'unknown_lead',
                       null, now() - interval '80 days')"""
        )
        su.execute("set local role hub_worker")
        counts = su.execute("select worker.prune_seen(75)").fetchone()[0]
        su.execute("reset role")
        left = [r[0] for r in su.execute("select call_id from private.transcript_seen where call_id like 'PS-%'")]
    assert counts == {"useless": 1, "old": 1, "keep_days": 75}
    assert left == ["PS-3"]


def test_the_down_file_drops_it_and_the_up_file_puts_it_back(su):
    with su.transaction(force_rollback=True):
        before = catalog(su)
        su.execute(DOWN.read_text(encoding="utf-8"))
        assert catalog(su) == []
        su.execute(UP.read_text(encoding="utf-8"))
        assert catalog(su) == before
        oid = su.execute("select 'worker.prune_seen(integer)'::regprocedure::oid").fetchone()[0]
        assert su.execute("select has_function_privilege('hub_worker', %s, 'execute')", [oid]).fetchone()[0]
        assert not su.execute("select has_function_privilege('anon', %s, 'execute')", [oid]).fetchone()[0]
