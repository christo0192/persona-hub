"""The worker's nightly functions (migration 20261204000800) against the fixture world of the role
matrix: the access check finds every role matching and catches a broken rule; the lead-open and
export functions answer the worker only; no web role can execute any of them."""

from __future__ import annotations

import hashlib

import psycopg
import pytest

from helpers import Api, ApiError, World

ACCESS_CHECK_RULE_BREAKER = """
create or replace function private.in_scope(p_lead private.lead, v private.access_ctx)
returns boolean
language sql
stable
as $$
  -- deliberately broken, test-only copy: managers no longer see their team's leads
  select coalesce(
    (p_lead).removed_at is null
    and ((v).app_role in ('leadership', 'admin') or (p_lead).owner_person_id = (v).person_id),
    false)
$$
"""


def as_worker(su: psycopg.Connection, statement: str, params=None, *, setup: tuple[str, ...] = ()):
    """Run one statement as hub_worker in a transaction that is rolled back."""
    with su.transaction(force_rollback=True):
        for s in setup:
            su.execute(s)
        su.execute("set local role hub_worker")
        return su.execute(statement, params or []).fetchall()


def key_of(world: World, key: str) -> str:
    return hashlib.sha256(str(world.users[key].user_id).encode()).hexdigest()[:16]


def test_every_role_of_the_matrix_matches(su, world):
    logs = su.execute("select count(*) from private.access_log").fetchone()[0]
    (result,) = as_worker(su, "select worker.access_check()")[0]
    assert result == {"users_checked": len(world.users), "differences": []}
    assert su.execute("select count(*) from private.access_log").fetchone()[0] == logs
    assert su.execute("select count(*) from private.rate_counter").fetchone()[0] == 0


def test_the_check_counts_what_the_rules_give(su, world):
    """The fixture's own independent scope (helpers.compute_scope) and list_leads agree, so the
    check's two sides are the same numbers; a lead moved to another manager on the lead row only
    (HR unchanged) makes both managers differ."""
    for key in ("pa_a1", "mgr_a", "leader"):
        total = Api(su, world.users[key]).call("list_leads", rollback=True, p_filters={}, p_size=1)["total"]
        assert total == len(world.scope[key])
    moved = sorted(lead for lead, f in world.leads.items() if f["owner"] == "pa_a1")[0]
    (result,) = as_worker(
        su, "select worker.access_check()",
        setup=(f"update private.lead set manager_person_id = {world.person_ids['mgr_b']} where lead_id = '{moved}'",),
    )[0]  # fmt: skip
    diffs = {d["user_key"]: (d["expected"], d["api"]) for d in result["differences"]}
    assert diffs == {
        key_of(world, "mgr_a"): (len(world.scope["mgr_a"]), len(world.scope["mgr_a"]) - 1),
        key_of(world, "mgr_b"): (len(world.scope["mgr_b"]), len(world.scope["mgr_b"]) + 1),
    }


def test_a_broken_scope_rule_is_caught(su, world):
    (result,) = as_worker(su, "select worker.access_check()", setup=(ACCESS_CHECK_RULE_BREAKER,))[0]
    managers = {k for k, u in world.users.items() if u.role == "manager"}
    caught = {d["user_key"] for d in result["differences"]}
    assert caught == {key_of(world, k) for k in managers if world.scope[k] - {
        lead for lead, f in world.leads.items() if f["owner"] == k}}
    assert caught  # at least one manager with a team


def test_the_check_returns_no_lead_data(su, world):
    (result,) = as_worker(su, "select worker.access_check()", setup=(ACCESS_CHECK_RULE_BREAKER,))[0]
    text = str(result)
    assert "@" not in text and "T-" not in text
    for d in result["differences"]:
        assert set(d) == {"user_key", "expected", "api"}


def test_lead_open_burst_counts_only(su, world):
    leader = world.users["leader"]
    setup = (
        "delete from private.access_log",
        "insert into private.access_log (user_id, app_role, action, lead_id)"
        f" select '{leader.user_id}', 'leadership', 'open_lead', 'T-A1-001' from generate_series(1, 5)",
    )
    (result,) = as_worker(su, "select worker.lead_open_burst(4)", setup=setup)[0]
    assert result == {"users_over": 1, "max_opens": 5}
    (result,) = as_worker(su, "select worker.lead_open_burst(5)", setup=setup)[0]
    assert result == {"users_over": 0, "max_opens": 5}


def test_export_rows_for_the_worker(su, world):
    rows = as_worker(su, "select r from worker.export_rows('leadership_allowlist') as r")
    assert "leader@example.test" in [r[0]["email"] for r in rows]
    assert set(rows[0][0]) == {"email", "added_by", "added_at", "note"}
    with pytest.raises(psycopg.errors.InvalidParameterValue):
        as_worker(su, "select worker.export_rows('app_user')")
    with pytest.raises(psycopg.errors.InvalidParameterValue):
        as_worker(su, "select worker.export_rows('access_log')")  # the log goes in increments only


def test_export_access_log_in_id_order_after_a_bound(su, world):
    with su.transaction(force_rollback=True):
        su.execute("delete from private.access_log")
        ids = [r[0] for r in su.execute(
            "insert into private.access_log (user_id, app_role, action, lead_id)"
            " select null, 'pa', 'open_lead', 'T-A1-001' from generate_series(1, 7) returning id"
        ).fetchall()]  # fmt: skip
        su.execute("delete from private.access_log where id = %s", [ids[4]])  # pruned: a gap
        su.execute("set local role hub_worker")

        def batch(after: int, limit: int) -> list[int]:
            return [r[0]["id"] for r in su.execute(
                "select r from worker.export_access_log(%s, %s) as r", [after, limit]).fetchall()]  # fmt: skip

        first = su.execute("select r from worker.export_access_log(0, 100) as r").fetchone()[0]
        assert set(first) == {"id", "user_id", "app_role", "action", "lead_id", "filters", "rows_returned", "at"}
        assert batch(0, 3) == ids[:3]
        assert batch(ids[2], 3) == [ids[3], ids[5], ids[6]]
        assert batch(ids[6], 3) == []


@pytest.mark.parametrize(
    "call",
    ["worker.access_check()", "worker.lead_open_burst(1)", "worker.export_rows('promise_mark')",
     "worker.export_access_log(0, 10)"],
)
@pytest.mark.parametrize("key", [None, "admin", "pa_a1"])
def test_no_web_role_can_run_them(as_user, call, key):
    with pytest.raises(ApiError) as info:
        as_user(key).query(f"select {call}")
    assert info.value.sqlstate == "42501"
