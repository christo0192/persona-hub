"""Load this lead (migration 20261225003200_lead_load): the ask, the poll and the status, the worker's
functions, the keep reason `loaded` and above all the access rules: an id never held, an erased id,
someone else's stored lead and someone else's removed lead read exactly the same, at the same time,
and nothing typed is kept unless the dashboard holds that id. Every id and row here is invented."""

from __future__ import annotations

import uuid
from datetime import datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

from helpers import CLOCK, ROOT, expect_error

MIGRATION = "20261225003200_lead_load.sql"
UP = ROOT / "supabase" / "migrations" / MIGRATION
DOWN = ROOT / "supabase" / "migrations_down" / MIGRATION

MINE = "9100000001"  # stored, pa_a1's (manager mgr_a)
OTHER_STORED = "9100000002"  # stored, pa_b1's
OTHER_REMOVED = "9100000003"  # removed: a removal record only
ERASED = "9100000004"  # under erasure
NEVER = "9100000005"  # never held
MINE_REMOVED = "9100000006"  # removed: a removal record only (the source names pa_a1)
GONE = "9100000007"  # stored, pa_a1's, but left the source (removed_at set)
PHONE = "9876543210"  # shaped like a phone number, never held
NEGATIVES = (NEVER, ERASED, OTHER_STORED, OTHER_REMOVED)
WORKER = "load-worker-1"
STATE_SQL = """insert into private.sync_state (lane, source, detail) values ('facts', 'lead_load', %s)
               on conflict (lane, source) do update set detail = excluded.detail"""
FLAG_SQL = """insert into private.app_flag (name, value) values (%s, %s)
              on conflict (name) do update set value = excluded.value"""
ROLES = ["pa", "manager", "leadership", "admin"]
OPEN = {"available": True, "reason": None, "opens_at": None}


def status_detail(**over) -> dict:
    detail = {"on": True, "beat_at": "2026-12-02T11:59:30+05:30", "work_start": "08:00", "work_stop": "22:00",
              "day_max": 40, "user_day_max": 10, "queue_max": 50, "limit": False, "limit_day": None}
    detail.update(over)
    return {k: v for k, v in detail.items() if v is not ...}


def status_row(**over):
    return STATE_SQL, [Jsonb(status_detail(**over))]


def flag(name: str, value):
    return FLAG_SQL, [name, Jsonb(value)]


def clean(conn: psycopg.Connection) -> None:
    conn.execute("delete from private.lead_load_request")
    conn.execute("delete from private.access_log where action = 'lead_load'")
    conn.execute("delete from private.lead where lead_id ~ '^91000000'")
    conn.execute("delete from private.lead_retired where lead_id ~ '^91000000'")
    conn.execute("delete from private.erasure_suppression where lead_id ~ '^91000000'")
    conn.execute("delete from private.sync_state where lane = 'facts' and source = 'lead_load'")
    conn.execute(*flag("lead_load_roles", []))
    conn.execute(*flag("clock_override", CLOCK))
    conn.execute(*flag("maintenance", False))


def store(conn, lead_id: str, owner: int | None, manager: int | None, *, removed: bool = False,
          entry: str = "2026-11-20") -> None:
    conn.execute(
        """insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage, entry_date,
                                     removed_at)
           values (%s, %s, %s, 'other', 'new', %s, case when %s then now() end)""",
        [lead_id, owner, manager, entry, removed])


@pytest.fixture(autouse=True)
def lead_load(su, world):
    """On for every role, open and beating at the fixture clock, with the invented ids in place."""
    clean(su)
    su.execute(*flag("lead_load_roles", ROLES))
    su.execute(*status_row())
    p = world.person_ids
    store(su, MINE, p["pa_a1"], p["mgr_a"])
    store(su, OTHER_STORED, p["pa_b1"], p["mgr_b"])
    store(su, GONE, p["pa_a1"], p["mgr_a"], removed=True)
    su.execute("insert into private.lead_retired (lead_id) values (%s), (%s)", [OTHER_REMOVED, MINE_REMOVED])
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values (%s, 'fixture')", [ERASED])
    yield su
    clean(su)


def ask(as_user, user: str, lead: str, key: uuid.UUID | None = None, **kw):
    return as_user(user).call("lead_load_ask", p_lead_id=lead, p_client_key=key or uuid.uuid4(), **kw)


def poll(as_user, user: str, request_id: int):
    return as_user(user).call("lead_load_poll", p_request_id=request_id)


def worker(conn: psycopg.Connection, statement: str, params=None, *, rows: bool = False):
    """Run one statement as hub_worker (in its own transaction)."""
    with conn.transaction():
        conn.execute("set local role hub_worker")
        cur = conn.execute(statement, params or [])
        out = cur.fetchall() if rows else cur.fetchone()[0]
        conn.execute("reset role")
    return out


def claim(conn, max_leads: int = 25, floor: int = 90):
    got = worker(conn, "select * from worker.lead_load_claim(%s, 600, %s, %s)", [WORKER, max_leads, floor], rows=True)
    return {r[0]: r[1:] for r in got}


def scope(conn, lead: str, owner, manager) -> int:
    return worker(conn, "select worker.lead_load_scope(%s, %s, %s, %s)", [WORKER, lead, owner, manager])


def finish(conn, lead: str | None, reason: str | None, analysis: str | None = None) -> int:
    return worker(conn, "select worker.lead_load_finish(%s, %s, %s, %s)", [WORKER, lead, reason, analysis])


def release_now(conn) -> None:
    conn.execute("update private.lead_load_request set release_at = now() - interval '1 second'")


def row(conn, request_id: int) -> dict:
    cur = conn.execute("select * from private.lead_load_request where request_id = %s", [request_id])
    values = cur.fetchone()
    return dict(zip([d.name for d in cur.description], values, strict=True)) if values else {}


def without_id(answer: dict) -> dict:
    return {k: v for k, v in answer.items() if k != "request_id"}


# ---------------------------------------------------------------------------
# The same answer for every negative
# ---------------------------------------------------------------------------


def test_every_negative_reads_the_same_from_ask_to_final_answer(as_user, world, su):
    asked = {lead: ask(as_user, "pa_a1", lead) for lead in NEGATIVES}
    answers = [without_id(a) for a in asked.values()]
    assert answers == [{"state": "queued", "status": OPEN}] * len(NEGATIVES)
    assert len({a["request_id"] for a in asked.values()}) == len(NEGATIVES)
    polls = [poll(as_user, "pa_a1", a["request_id"]) for a in asked.values()]
    assert polls == [{"state": "loading"}] * len(NEGATIVES)

    groups = claim(su)
    assert set(groups) == {None, OTHER_STORED, OTHER_REMOVED}  # never held and erased: no id kept
    assert groups[None][0] == 2 and groups[OTHER_STORED][2] is True and groups[OTHER_REMOVED][3] is True
    p = world.person_ids
    assert scope(su, OTHER_STORED, None, None) == 0  # the stored row decides
    assert scope(su, OTHER_REMOVED, p["pa_b1"], p["mgr_b"]) == 0
    finish(su, None, "not_held")
    finish(su, OTHER_STORED, "out_of_scope")
    finish(su, OTHER_REMOVED, "out_of_scope")
    # done, but nothing before the release time
    assert [poll(as_user, "pa_a1", a["request_id"]) for a in asked.values()] == [{"state": "loading"}] * 4
    release_now(su)
    assert [poll(as_user, "pa_a1", a["request_id"]) for a in asked.values()] == [{"state": "not_available"}] * 4


def test_nothing_typed_is_kept_for_an_id_not_held(as_user, su):
    for lead in (NEVER, ERASED, PHONE):
        ask(as_user, "pa_a1", lead)
    ask(as_user, "pa_a1", OTHER_STORED)
    for lead in (NEVER, ERASED, PHONE):
        assert su.execute("select count(*) from private.lead_load_request r where r::text like %s",
                          [f"%{lead}%"]).fetchone()[0] == 0, lead
        assert su.execute("select count(*) from private.access_log a where a::text like %s",
                          [f"%{lead}%"]).fetchone()[0] == 0, lead
    held = su.execute("select held, lead_id from private.lead_load_request order by request_id").fetchall()
    assert held == [(False, None), (False, None), (False, None), (True, OTHER_STORED)]
    logged = su.execute("select lead_id from private.access_log where action = 'lead_load' order by id").fetchall()
    assert [r[0] for r in logged] == [None, None, None, OTHER_STORED]


@pytest.mark.parametrize("bad", ["abc", "123456", "1234567890123", "98765 43210", "T-A1-001", "", " 9100000001"])
def test_only_digit_ids_are_accepted_and_nothing_is_kept(as_user, su, bad):
    expect_error("invalid_argument", ask, as_user, "pa_a1", bad)
    assert su.execute("select count(*) from private.lead_load_request").fetchone()[0] == 0
    assert su.execute("select count(*) from private.access_log where action = 'lead_load'").fetchone()[0] == 0


def test_a_retry_returns_its_request_without_comparing_ids(as_user, su):
    key = uuid.uuid4()
    first = ask(as_user, "pa_a1", NEVER, key)
    assert ask(as_user, "pa_a1", OTHER_STORED, key) == first
    first = ask(as_user, "pa_a1", OTHER_STORED, key2 := uuid.uuid4())
    assert ask(as_user, "pa_a1", NEVER, key2) == first
    # a second ask for the same id is a new request, held or not
    assert ask(as_user, "pa_a1", OTHER_STORED)["request_id"] != first["request_id"]
    assert su.execute("select count(*) from private.lead_load_request").fetchone()[0] == 3


def test_ready_at_once_for_a_stored_lead_the_caller_may_open(as_user, su):
    for user in ("pa_a1", "mgr_a", "leader", "admin"):
        got = ask(as_user, user, MINE)
        assert got == {"request_id": None, "state": "ready", "status": OPEN}, user
    assert ask(as_user, "leader", OTHER_STORED)["state"] == "ready"
    assert su.execute("select count(*) from private.lead_load_request").fetchone()[0] == 0
    filters = su.execute("select lead_id, filters from private.access_log where action = 'lead_load' order by id"
                         ).fetchall()
    assert filters == [(MINE, {"ready": True})] * 4 + [(OTHER_STORED, {"ready": True})]
    # a stored lead that left the source is out of every scope: queued like any other
    assert without_id(ask(as_user, "pa_a1", GONE)) == {"state": "queued", "status": OPEN}


def test_a_loaded_lead_is_ready_for_its_askers_in_scope_only(as_user, world, su):
    mine = ask(as_user, "pa_a1", MINE_REMOVED)["request_id"]
    other = ask(as_user, "pa_b1", MINE_REMOVED)["request_id"]
    leader = ask(as_user, "leader", MINE_REMOVED)["request_id"]
    claim(su)
    p = world.person_ids
    assert scope(su, MINE_REMOVED, p["pa_a1"], p["mgr_a"]) == 2
    with su.transaction():
        store(su, MINE_REMOVED, p["pa_a1"], p["mgr_a"], entry="2026-01-05")
        assert worker(su, "select worker.lead_load_mark_loaded(%s, %s)", [WORKER, MINE_REMOVED]) == 2
    assert finish(su, MINE_REMOVED, "out_of_scope", "none") == 3
    assert poll(as_user, "pa_a1", mine) == {"state": "ready", "analysis": "none"}
    assert poll(as_user, "leader", leader) == {"state": "ready", "analysis": "none"}
    assert poll(as_user, "pa_b1", other) == {"state": "loading"}  # before the release time
    release_now(su)
    assert poll(as_user, "pa_b1", other) == {"state": "not_available"}
    outcomes = su.execute("select outcome, reason from private.lead_load_request order by request_id").fetchall()
    assert outcomes == [("loaded", None), ("not_available", "out_of_scope"), ("loaded", None)]


def test_poll_is_the_callers_own_request_only(as_user, su):
    rid = ask(as_user, "pa_a1", NEVER)["request_id"]
    expect_error("not_found", poll, as_user, "pa_a2", rid)
    expect_error("not_found", poll, as_user, "pa_a1", rid + 1000)
    expect_error("invalid_argument", poll, as_user, "pa_a1", 0)
    for user in ("pa_disabled", "pa_left", "nobody"):
        expect_error("not_authorised", as_user(user).call, "lead_load_poll", p_request_id=rid)


# ---------------------------------------------------------------------------
# Scope: private.in_scope itself, on a table of cases
# ---------------------------------------------------------------------------

SCOPE_USERS = ("pa_a1", "pa_a2", "mgr_a", "mgr_b", "pa_b1", "leader", "admin", "pa_disabled", "pa_left")
SCOPE_CASES = (  # (lead, owner, manager) as the worker works them out from the source
    ("9100000011", "pa_a1", "mgr_a"),
    ("9100000012", "pa_b1", "mgr_b"),
    ("9100000013", None, None),
    ("9100000014", "pa_disabled", "mgr_a"),
    ("9100000015", "pa_left", "mgr_a"),
)


def expected_scope(world, user: str, owner: str | None, manager: str | None) -> bool:
    role = world.users[user].role
    if role in ("leadership", "admin"):
        return True
    if role == "denied":
        return False
    return user in (owner, manager)


def test_scope_matches_the_rule_on_a_table_of_cases(world, su):
    p = world.person_ids
    for lead, _o, _m in SCOPE_CASES:
        for user in SCOPE_USERS:
            su.execute("insert into private.lead_load_request (user_id, lead_id, held, client_key, ask_day) "
                       "values (%s, %s, true, %s, '2026-12-02')", [world.users[user].user_id, lead, uuid.uuid4()])
    assert len(claim(su)) == len(SCOPE_CASES)
    for lead, owner, manager in SCOPE_CASES:
        n = scope(su, lead, p.get(owner), p.get(manager))
        got = dict(su.execute("select user_id, in_scope from private.lead_load_request where lead_id = %s",
                              [lead]).fetchall())
        want = {world.users[u].user_id: expected_scope(world, u, owner, manager) for u in SCOPE_USERS}
        assert got == want, lead
        assert n == sum(want.values())
        # and the same as private.in_scope judges a stored row of that owner and manager
        for user in SCOPE_USERS:
            same = su.execute(
                """select (private.chat_access(%s)).app_role <> 'none'
                          and private.in_scope(jsonb_populate_record(null::private.lead, jsonb_build_object(
                              'lead_id', %s::text, 'owner_person_id', %s::bigint, 'manager_person_id', %s::bigint)),
                              private.chat_access(%s))""",
                [world.users[user].user_id, lead, p.get(owner), p.get(manager), world.users[user].user_id],
            ).fetchone()[0]
            assert same is want[world.users[user].user_id], (lead, user)


def test_scope_of_a_stored_lead_uses_the_stored_row(world, su, as_user):
    for user in ("pa_a1", "pa_b1"):
        su.execute("insert into private.lead_load_request (user_id, lead_id, held, client_key, ask_day) "
                   "values (%s, %s, true, %s, '2026-12-02')", [world.users[user].user_id, MINE, uuid.uuid4()])
    claim(su)
    p = world.person_ids
    assert scope(su, MINE, p["pa_b1"], p["mgr_b"]) == 1  # the source's owner is ignored
    got = dict(su.execute("select user_id, in_scope from private.lead_load_request").fetchall())
    assert got == {world.users["pa_a1"].user_id: True, world.users["pa_b1"].user_id: False}


# ---------------------------------------------------------------------------
# Status, caps and limits: never by id
# ---------------------------------------------------------------------------


def status_of(as_user, *setup, user="pa_a1"):
    return as_user(user).call("lead_load_status", rollback=True, setup=list(setup))


@pytest.mark.parametrize("setup,reason,available", [
    ([flag("lead_load_roles", [])], "role", False),
    ([flag("lead_load_roles", ["admin"])], "role", False),
    ([flag("lead_load_roles", "pa")], "role", False),
    ([("delete from private.sync_state where lane = 'facts' and source = 'lead_load'", [])], "off", False),
    ([status_row(on=False)], "off", False),
    ([status_row(limit=True, limit_day="2026-12-02")], "limit", False),
    ([status_row(limit=True, limit_day="2026-12-01")], None, True),  # yesterday's flag
    ([status_row(day_max=0)], "limit", False),
    ([status_row(queue_max=1), ("insert into private.lead_load_request (user_id, held, client_key, ask_day) "
                                "values (gen_random_uuid(), false, gen_random_uuid(), '2026-12-02')", [])],
     "busy", False),
    ([flag("clock_override", "2026-12-02T23:00:00+05:30")], "hours", True),
    ([status_row(beat_at="2026-12-02T11:57:00+05:30")], "worker_down", True),
])
def test_status_reasons(as_user, setup, reason, available):
    s = status_of(as_user, *setup)
    assert (s["available"], s["reason"]) == (available, reason)


def test_status_times(as_user):
    s = status_of(as_user, flag("clock_override", "2026-12-02T23:00:00+05:30"))
    assert datetime.fromisoformat(s["opens_at"]) == datetime.fromisoformat("2026-12-03T08:00:00+05:30")
    s = status_of(as_user, status_row(day_max=0))
    assert datetime.fromisoformat(s["opens_at"]) == datetime.fromisoformat("2026-12-03T08:00:00+05:30")


def test_caps_refuse_alike_for_every_id(as_user, world, su):
    a1 = world.users["pa_a1"].user_id
    for _ in range(10):
        su.execute("insert into private.lead_load_request (user_id, held, client_key, ask_day, state, outcome, "
                   "finished_at, done_day) values (%s, false, gen_random_uuid(), '2026-12-02', 'done', "
                   "'not_available', now(), '2026-12-02')", [a1])
    refused = [without_id(ask(as_user, "pa_a1", lead)) for lead in (*NEGATIVES, MINE_REMOVED)]
    assert all(r == refused[0] for r in refused)
    assert refused[0]["state"] == "refused" and refused[0]["status"]["reason"] == "user_day_cap"
    # another person is not held by pa_a1's cap; the day's loads hold everyone
    assert ask(as_user, "pa_a2", NEVER)["state"] == "queued"
    su.execute("update private.lead_load_request set outcome = 'loaded' where user_id = %s", [a1])
    su.execute(*status_row(day_max=10))
    refused = [without_id(ask(as_user, "pa_a2", lead)) for lead in NEGATIVES]
    assert all(r == refused[0] for r in refused) and refused[0]["status"]["reason"] == "limit"
    logged = su.execute("select filters from private.access_log where action = 'lead_load' and filters ? 'refused'"
                        ).fetchall()
    assert {r[0]["refused"] for r in logged} == {"user_day_cap", "limit"}


def test_role_and_off_refuse_and_keep_no_request(as_user, su):
    su.execute(*flag("lead_load_roles", ["admin"]))
    assert without_id(ask(as_user, "pa_a1", NEVER)) == without_id(ask(as_user, "pa_a1", OTHER_STORED))
    assert ask(as_user, "pa_a1", MINE)["state"] == "refused"  # role first, even for a lead in scope
    assert su.execute("select count(*) from private.lead_load_request").fetchone()[0] == 0


def test_rate_limit_and_maintenance(as_user, world, su):
    su.execute("insert into private.rate_counter (user_id, action, minute, n) values "
               "(%s, 'lead_load', date_trunc('minute', now()), 10)", [world.users["pa_a1"].user_id])
    expect_error("rate_limited", ask, as_user, "pa_a1", NEVER)
    su.execute(*flag("maintenance", True))
    expect_error("maintenance", ask, as_user, "pa_a2", NEVER)
    assert su.execute("select count(*) from private.lead_load_request").fetchone()[0] == 0


def test_queued_answers_follow_the_worker_not_the_id(as_user, su):
    rids = [ask(as_user, "pa_a1", lead)["request_id"] for lead in (NEVER, OTHER_REMOVED)]
    su.execute(*flag("clock_override", "2026-12-02T23:00:00+05:30"))
    asleep = [poll(as_user, "pa_a1", r) for r in rids]
    assert [a["state"] for a in asleep] == ["asleep"] * 2
    eight = datetime.fromisoformat("2026-12-03T08:00:00+05:30")
    assert {datetime.fromisoformat(a["opens_at"]) for a in asleep} == {eight}
    su.execute(*flag("clock_override", CLOCK))
    su.execute(*status_row(beat_at="2026-12-02T11:50:00+05:30"))
    assert [poll(as_user, "pa_a1", r) for r in rids] == [{"state": "paused"}] * 2
    su.execute(*status_row(limit=True, limit_day="2026-12-02"))
    assert [poll(as_user, "pa_a1", r)["state"] for r in rids] == ["limit"] * 2
    su.execute(*status_row())
    su.execute("update private.lead_load_request set asked_at = now() - interval '4 minutes'")
    assert [poll(as_user, "pa_a1", r) for r in rids] == [{"state": "slow"}] * 2


# ---------------------------------------------------------------------------
# Failures, reclaim and expiry
# ---------------------------------------------------------------------------


def test_a_batch_read_error_reads_failed_for_every_asker(as_user, world, su):
    rids = [ask(as_user, "pa_a1", lead)["request_id"] for lead in (NEVER, OTHER_REMOVED)]
    claim(su)
    scope(su, OTHER_REMOVED, world.person_ids["pa_b1"], None)
    for lead in (None, OTHER_REMOVED):
        worker(su, "select worker.lead_load_fail(%s, %s, 'read_error', true, true)", [WORKER, lead])
    assert su.execute("select state, in_scope from private.lead_load_request").fetchall() == [("queued", None)] * 2
    claim(su)  # the second attempt
    for lead in (None, OTHER_REMOVED):
        worker(su, "select worker.lead_load_fail(%s, %s, 'read_error', true, true)", [WORKER, lead])
    release_now(su)
    assert [poll(as_user, "pa_a1", r) for r in rids] == [{"state": "failed"}] * 2


def test_a_write_error_reads_failed_only_for_askers_in_scope(as_user, world, su):
    mine = ask(as_user, "pa_a1", MINE_REMOVED)["request_id"]
    other = ask(as_user, "pa_b1", MINE_REMOVED)["request_id"]
    claim(su)
    scope(su, MINE_REMOVED, world.person_ids["pa_a1"], world.person_ids["mgr_a"])
    worker(su, "select worker.lead_load_fail(%s, %s, 'write_error', false, false)", [WORKER, MINE_REMOVED])
    release_now(su)
    assert poll(as_user, "pa_a1", mine) == {"state": "failed"}
    assert poll(as_user, "pa_b1", other) == {"state": "not_available"}


def test_reclaim_and_expiry(as_user, su):
    rids = [ask(as_user, "pa_a1", lead)["request_id"] for lead in (NEVER, OTHER_REMOVED, OTHER_STORED)]
    claim(su)
    su.execute("update private.lead_load_request set lease_until = now() - interval '1 second'")
    su.execute("update private.lead_load_request set attempts = 2 where request_id = %s", [rids[2]])
    got = worker(su, "select worker.lead_load_reclaim(14)")
    assert got == {"requeued": 2, "failed": 1, "expired": 0}
    assert row(su, rids[2])["reason"] == "worker_lost"
    su.execute("update private.lead_load_request set asked_at = now() - interval '15 hours' where state = 'queued'")
    assert worker(su, "select worker.lead_load_reclaim(14)") == {"requeued": 0, "failed": 0, "expired": 2}
    release_now(su)
    assert [poll(as_user, "pa_a1", r) for r in rids] == [{"state": "expired"}] * 2 + [{"state": "failed"}]
    for bad in (0, 49, None):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select worker.lead_load_reclaim(%s)", [bad])


def test_worker_writes_are_fenced_on_the_worker_id(as_user, su):
    ask(as_user, "pa_a1", OTHER_REMOVED)
    claim(su)
    assert worker(su, "select worker.lead_load_finish('someone-else', %s, 'x', null)", [OTHER_REMOVED]) == 0
    assert worker(su, "select worker.lead_load_mark_loaded('someone-else', %s)", [OTHER_REMOVED]) == 0
    assert worker(su, "select worker.lead_load_fail('someone-else', %s, 'x', false, false)", [OTHER_REMOVED]) == 0
    assert su.execute("select state from private.lead_load_request").fetchone()[0] == "running"


def test_claim_bounds_and_order(as_user, su):
    for lead in (OTHER_STORED, OTHER_REMOVED, MINE_REMOVED):
        ask(as_user, "pa_a2", lead)
    assert set(claim(su, max_leads=2)) == {OTHER_STORED, OTHER_REMOVED}
    assert set(claim(su, max_leads=2)) == {MINE_REMOVED}
    for args in ((WORKER, 59, 25, 90), (WORKER, 600, 0, 90), (WORKER, 600, 51, 90), (WORKER, 600, 25, 29),
                 ("", 600, 25, 90)):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select * from worker.lead_load_claim(%s, %s, %s, %s)", list(args), rows=True)


# ---------------------------------------------------------------------------
# Keep reason, erasure, prune, counts, the access log
# ---------------------------------------------------------------------------

OPTS = {"months": 2, "quiet": 60, "grace": 7, "keep_enrolled": True}


def test_keep_reason_loaded_holds_the_lead_until_the_prune(world, su):
    lead = "9100000021"
    store(su, lead, world.person_ids["pa_a1"], world.person_ids["mgr_a"], entry="2026-01-05")
    su.execute("""insert into private.lead_load_request (user_id, lead_id, held, client_key, ask_day, state,
                      outcome, in_scope, finished_at, done_day)
                  values (%s, %s, true, gen_random_uuid(), '2026-12-02', 'done', 'loaded', true, now(),
                          '2026-12-02')""",
               [world.users["pa_a1"].user_id, lead])
    reason = su.execute("select keep_reason from private.retention_scan(array[%s], date '2026-12-02', 2, 60, 7, true)",
                        [lead]).fetchone()[0]
    assert reason == "loaded"
    got = worker(su, "select worker.retire_leads(%s, %s)", [[lead], Jsonb(OPTS)])
    assert (got["kept"], got["retired"]) == (1, 0)
    su.execute("update private.lead_load_request set finished_at = now() - interval '15 days'")
    assert worker(su, "select worker.prune_lead_load(14)") == {"lead_load_request": 1}
    got = worker(su, "select worker.retire_leads(%s, %s)", [[lead], Jsonb(OPTS)])
    assert (got["kept"], got["retired"]) == (0, 1)
    assert su.execute("select count(*) from private.lead_retired where lead_id = %s", [lead]).fetchone()[0] == 1
    for bad in (0, 32, None):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select worker.prune_lead_load(%s)", [bad])


def test_the_prune_keeps_open_requests(as_user, su):
    ask(as_user, "pa_a1", NEVER)
    su.execute("update private.lead_load_request set asked_at = now() - interval '40 days'")
    assert worker(su, "select worker.prune_lead_load(1)") == {"lead_load_request": 0}


def erase(su, lead: str) -> None:
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values (%s, 'fixture')", [lead])


def test_an_erasure_while_polled_reads_like_an_id_never_held(as_user, world, su):
    held = ask(as_user, "pa_a1", OTHER_REMOVED)["request_id"]
    never = ask(as_user, "pa_a1", NEVER)["request_id"]
    claim(su)
    scope(su, OTHER_REMOVED, world.person_ids["pa_b1"], None)
    queued_held = ask(as_user, "pa_a2", OTHER_STORED)["request_id"]
    erase(su, OTHER_REMOVED)
    erase(su, OTHER_STORED)
    # no id is left; the running request is answered at once, the queued one waits as not held
    for rid in (held, queued_held):
        got = row(su, rid)
        assert (got["lead_id"], got["held"], got["in_scope"]) == (None, False, None)
    assert (row(su, held)["state"], row(su, held)["outcome"]) == ("done", "not_available")
    assert row(su, held)["release_at"] == row(su, never)["release_at"]
    assert row(su, queued_held)["state"] == "queued"
    # the same answers as the id never held, before and after the release
    assert poll(as_user, "pa_a1", held) == poll(as_user, "pa_a1", never) == {"state": "loading"}
    finish(su, None, "not_held")
    release_now(su)
    assert poll(as_user, "pa_a1", held) == poll(as_user, "pa_a1", never) == {"state": "not_available"}
    # the rows stay: the day's asks are not given back
    assert su.execute("select count(*) from private.lead_load_request").fetchone()[0] == 3
    assert su.execute("select count(*) from private.lead_load_request r where r::text like %s",
                      [f"%{OTHER_REMOVED}%"]).fetchone()[0] == 0


def test_an_erasure_ends_the_keep_reason(world, su):
    lead = "9100000022"
    store(su, lead, world.person_ids["pa_a1"], world.person_ids["mgr_a"], entry="2026-01-05")
    su.execute("""insert into private.lead_load_request (user_id, lead_id, held, client_key, ask_day, state,
                      outcome, in_scope, finished_at, done_day)
                  values (%s, %s, true, gen_random_uuid(), '2026-12-02', 'done', 'loaded', true, now(),
                          '2026-12-02')""",
               [world.users["pa_a1"].user_id, lead])
    erase(su, lead)
    reason = su.execute("select keep_reason from private.retention_scan(array[%s], date '2026-12-02', 2, 60, 7, true)",
                        [lead]).fetchone()[0]
    assert reason is None
    assert su.execute("select outcome, lead_id from private.lead_load_request").fetchone() == ("not_available", None)


def test_declined_askers_are_answered_and_left_alone_by_a_retry(as_user, world, su):
    mine = ask(as_user, "pa_a1", MINE_REMOVED)["request_id"]
    other = ask(as_user, "pa_b1", MINE_REMOVED)["request_id"]
    claim(su)
    assert scope(su, MINE_REMOVED, world.person_ids["pa_a1"], world.person_ids["mgr_a"]) == 1
    assert worker(su, "select worker.lead_load_decline(%s, %s, 'out_of_scope')", [WORKER, MINE_REMOVED]) == 1
    assert (row(su, other)["state"], row(su, other)["outcome"]) == ("done", "not_available")
    assert worker(su, "select worker.lead_load_fail(%s, %s, 'write_error', true, false)", [WORKER, MINE_REMOVED]) == 1
    assert row(su, mine)["state"] == "queued" and row(su, other)["state"] == "done"
    su.execute("update private.lead_load_request set lease_until = now() - interval '1 second' where state = 'running'")
    assert worker(su, "select worker.lead_load_reclaim(14)")["requeued"] == 0
    release_now(su)
    assert poll(as_user, "pa_b1", other) == {"state": "not_available"}


def test_extend_renews_only_this_workers_running_requests(as_user, su):
    ask(as_user, "pa_a1", OTHER_REMOVED)
    ask(as_user, "pa_a1", NEVER)
    claim(su)
    assert worker(su, "select worker.lead_load_extend(%s, %s, 1800)", [WORKER, OTHER_REMOVED]) == 1
    assert worker(su, "select worker.lead_load_extend(%s, null, 1800)", [WORKER]) == 2
    assert worker(su, "select worker.lead_load_extend('someone-else', null, 1800)") == 0
    su.execute("update private.lead_load_request set lease_until = now() - interval '1 second'")
    worker(su, "select worker.lead_load_reclaim(14)")
    assert worker(su, "select worker.lead_load_extend(%s, null, 1800)", [WORKER]) == 0
    for bad in (59, 1801, None):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select worker.lead_load_extend(%s, null, %s)", [WORKER, bad])


def test_counts_hold_no_id_and_count_the_probe(as_user, su):
    for lead in NEGATIVES:
        ask(as_user, "pa_a1", lead)
    ask(as_user, "pa_a2", NEVER)
    claim(su)
    finish(su, None, "not_held")
    finish(su, OTHER_STORED, "out_of_scope")
    finish(su, OTHER_REMOVED, "not_in_source")
    counts = worker(su, "select worker.lead_load_counts()")
    assert counts["asks"] == 5 and counts["not_available"] == 5 and counts["probe_max"] == 4
    assert counts["not_available_by_reason"] == {"not_held": 3, "out_of_scope": 1, "not_in_source": 1}
    assert counts["queued"] == 0 and counts["running"] == 0
    for lead in NEGATIVES:
        assert lead not in str(counts)


def test_admin_access_log_accepts_lead_load(as_user, su):
    ask(as_user, "pa_a1", NEVER)
    ask(as_user, "pa_a1", OTHER_STORED)
    rows = as_user("admin").call("admin_access_log", p_action="lead_load")["rows"]
    assert [r["lead_id"] for r in rows] == [OTHER_STORED, None]
    assert all(set(r["filters"]) == {"request_id"} for r in rows)


def test_worker_role_cannot_touch_the_table_or_the_api(su):
    for statement in ("select * from private.lead_load_request", "select api.lead_load_status()"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            worker(su, statement)


def test_the_down_file_keeps_audit_rows_and_the_up_file_puts_everything_back(as_user, su):
    ask(as_user, "pa_a1", OTHER_STORED)
    with su.transaction(force_rollback=True):
        su.execute(DOWN.read_text(encoding="utf-8"))
        assert su.execute("select to_regclass('private.lead_load_request')").fetchone()[0] is None
        assert su.execute("select count(*) from pg_proc where proname like 'lead\\_load\\_%%' "
                          "or proname = 'prune_lead_load'").fetchone()[0] == 0
        assert su.execute("select count(*) from pg_trigger where tgname = 'lead_load_erased'").fetchone()[0] == 0
        assert su.execute("select count(*) from private.access_log where action = 'lead_load'").fetchone()[0] == 1
        assert su.execute("select count(*) from private.rate_limit where action like 'lead\\_load%%'"
                          ).fetchone()[0] == 0
        assert su.execute("select count(*) from private.app_flag where name = 'lead_load_roles'").fetchone()[0] == 0
        assert "loaded" not in su.execute(
            "select prosrc from pg_proc where proname = 'retention_scan'").fetchone()[0]
        su.execute(UP.read_text(encoding="utf-8"))
        assert su.execute("select count(*) from private.rate_limit where action like 'lead\\_load%%'"
                          ).fetchone()[0] == 2
        assert "'loaded'" in su.execute("select prosrc from pg_proc where proname = 'retention_scan'").fetchone()[0]
