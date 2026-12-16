"""Lead chat (migration 20261213002000_lead_chat): the question queue, the three browser functions
(api.chat_open, api.chat_ask, api.chat_poll) and api.chat_clear, the worker's functions, the
status ladder, the group figures, retention, and above all isolation: no function may hand one
person another person's thread, or one lead's record another lead's data. Every row here is
invented; masking vectors come from worker/tests/fixtures/mask_vectors.json."""

from __future__ import annotations

import json
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

from helpers import CLOCK, ROOT, Api, ApiError, expect_error

MIGRATION = "20261213002000_lead_chat.sql"
UP = ROOT / "supabase" / "migrations" / MIGRATION
DOWN = ROOT / "supabase" / "migrations_down" / MIGRATION
VECTORS = json.loads((ROOT / "worker" / "tests" / "fixtures" / "mask_vectors.json").read_text(encoding="utf-8"))
API_ROLES = ("anon", "authenticated", "service_role")

LEAD = "T-A1-001"  # pa_a1's lead (manager mgr_a); calls C-T-A1-001-1 and -2 and 60 unconnected ones
LEAD2 = "T-A1-002"  # pa_a1's second lead
OTHER = "T-A2-001"  # pa_a2's lead, same manager (mgr_a sees both)
FOREIGN = "T-B1-001"  # pa_b1's lead (another team)
WORKER = "chat-worker-1"
STATE_SQL = """insert into private.sync_state (lane, source, detail) values ('analysis', 'chat', %s)
               on conflict (lane, source) do update set detail = excluded.detail"""
FLAG_SQL = """insert into private.app_flag (name, value) values (%s, %s)
              on conflict (name) do update set value = excluded.value"""


def status_detail(**over) -> dict:
    detail = {"on": True, "open": True, "reason": None, "until": None, "work_start": "08:00",
              "work_stop": "22:00", "last_claim_at": "21:57", "day_max": 100, "user_day_max": 20,
              "queue_max": 20, "keep_days": 30, "beat_at": "2026-12-02T11:59:30+05:30"}
    detail.update(over)
    return {k: v for k, v in detail.items() if v is not ...}


def status_row(**over):
    return STATE_SQL, [Jsonb(status_detail(**over))]


def flag(name: str, value):
    return FLAG_SQL, [name, Jsonb(value)]


def clock(at: str):
    return flag("clock_override", at)


def clean(conn: psycopg.Connection) -> None:
    conn.execute("delete from private.chat_request")
    conn.execute("delete from private.chat_usage")
    conn.execute("delete from private.chat_user_day")
    conn.execute("delete from private.access_log where action like 'chat%%'")
    conn.execute("delete from private.sync_state where lane = 'analysis' and source = 'chat'")
    conn.execute(*flag("chat_roles", ["pa", "manager", "leadership", "admin"]))
    conn.execute(*flag("chat_peer_replies", True))  # the seeded value
    conn.execute(*flag("clock_override", CLOCK))
    conn.execute(*flag("maintenance", False))
    conn.execute("delete from private.app_flag where name = 'codex_paused_until'")


@pytest.fixture(autouse=True)
def chat(su):
    """Chat on and open (a fresh status row at the fixture clock), nothing asked yet."""
    clean(su)
    su.execute(*status_row())
    yield su
    clean(su)


def key() -> uuid.UUID:
    return uuid.uuid4()


def ask(as_user, user: str, lead: str = LEAD, question: str = "What did we promise this lead?", **kw):
    return as_user(user).call("chat_ask", p_lead_id=lead, p_question=question,
                              p_client_key=kw.pop("client_key", key()), **kw)


def worker(conn: psycopg.Connection, statement: str, params=None):
    """Run one statement as hub_worker (in its own transaction, or a savepoint inside one)."""
    with conn.transaction():
        conn.execute("set local role hub_worker")
        value = conn.execute(statement, params or []).fetchone()[0]
        conn.execute("reset role")
    return value


def claim(conn, worker_id: str = WORKER, lease: int = 180, queue_max: int = 180):
    return worker(conn, "select worker.chat_claim(%s, %s, %s)", [worker_id, lease, queue_max])


def context(conn, request_id: int, worker_id: str = WORKER, opts=None):
    return worker(conn, "select worker.chat_context(%s, %s, %s)", [request_id, worker_id, Jsonb(opts or {})])


def finish(conn, request_id, state="done", answer=None, reason=None, run=None, worker_id=WORKER):
    if state == "done" and answer is None:
        answer = {"text": "An invented answer.", "citations": [{"ref": "C1"}], "coverage": "full"}
    return worker(conn, "select worker.chat_finish(%s, %s, %s, %s, %s, %s)",
                  [request_id, worker_id, state, None if answer is None else Jsonb(answer), reason,
                   None if run is None else Jsonb(run)])


def row(conn, request_id: int) -> dict:
    cur = conn.execute("select * from private.chat_request where request_id = %s", [request_id])
    names = [d.name for d in cur.description]
    values = cur.fetchone()
    return dict(zip(names, values, strict=True)) if values else {}


def usage(conn) -> dict:
    cur = conn.execute("select * from private.chat_usage where day = '2026-12-02'")
    values = cur.fetchone()
    return dict(zip([d.name for d in cur.description], values, strict=True)) if values else {}


def logs(conn, action: str) -> list[tuple]:
    return conn.execute(
        "select user_id, lead_id, filters, rows_returned from private.access_log where action = %s order by id",
        [action]).fetchall()


def insert_turn(conn, user_id, lead, state="done", text="An invented earlier answer.", question="Earlier?",
                masked=True, asked_at=None):
    answer = Jsonb({"text": text}) if state == "done" else None
    finished = None if state in ("queued", "running") else "now()"
    return conn.execute(
        f"""insert into private.chat_request (user_id, lead_id, client_key, question, question_masked, state,
                progress, answer, finished_at, lease_until, worker_id, asked_at)
            values (%s, %s, %s, %s, %s, %s, %s, %s, {finished or 'null'},
                    case when %s = 'running' then now() + interval '3 minutes' end,
                    case when %s = 'running' then 'other-worker' end, coalesce(%s, now()))
            returning request_id""",
        [user_id, lead, uuid.uuid4(), question, masked, state,
         "finished" if finished else ("reading" if state == "running" else "queued"), answer, state, state,
         asked_at]).fetchone()[0]


@contextmanager
def acting(conn: psycopg.Connection, user):
    """Inside an open transaction: act as the user for the statements in the block."""
    claims = {"sub": str(user.user_id), "role": "authenticated", "aud": "authenticated", "email": user.email}
    with conn.transaction():
        conn.execute("select set_config('request.jwt.claims', %s, true)", [json.dumps(claims)])
        conn.execute("set local role authenticated")
        yield conn
        conn.execute("reset role")


# ---------------------------------------------------------------------------
# api.chat_ask
# ---------------------------------------------------------------------------


def test_chat_ask_happy_path_queues_and_logs(as_user, world, su):
    out = ask(as_user, "pa_a1")
    assert set(out) == {"request_id", "state", "position", "status"}
    assert out["state"] == "queued" and out["position"] == 0 and out["request_id"] > 0
    r = row(su, out["request_id"])
    assert r["user_id"] == world.users["pa_a1"].user_id and r["lead_id"] == LEAD
    assert r["question"] == "What did we promise this lead?" and r["question_masked"] is False
    assert r["state"] == "queued" and r["progress"] == "queued" and r["finished_at"] is None
    assert su.execute("select asked, ran from private.chat_user_day").fetchall() == [(1, 0)]
    assert usage(su)["asked"] == 1
    assert logs(su, "chat_ask") == [(world.users["pa_a1"].user_id, LEAD, {"request_id": out["request_id"]}, 1)]
    # the caller now has an open question: the status says so, with its lead
    assert out["status"]["reason"] == "one_at_a_time" and out["status"]["pending_lead_id"] == LEAD
    assert out["status"]["user_left_today"] == 19


def test_chat_ask_position_counts_queued_ahead(as_user, su):
    first = ask(as_user, "pa_a2", OTHER)
    second = ask(as_user, "pa_a1")
    assert first["position"] == 0 and second["position"] == 1
    poll = as_user("pa_a1").call("chat_poll", p_request_id=second["request_id"])
    assert poll["position"] == 1


@pytest.mark.parametrize("user,lead", [("pa_a1", FOREIGN), ("pa_a1", OTHER), ("pa_b1", LEAD), ("mgr_b", LEAD)])
def test_chat_functions_out_of_scope_lead_not_found(as_user, su, user, lead):
    expect_error("not_found", ask, as_user, user, lead)
    expect_error("not_found", as_user(user).call, "chat_open", p_lead_id=lead)
    expect_error("not_found", as_user(user).call, "chat_clear", p_lead_id=lead)
    assert su.execute("select count(*) from private.chat_request").fetchone()[0] == 0


def test_chat_functions_removed_lead_not_found(as_user, su):
    removed = [("update private.lead set removed_at = now() where lead_id = %s", [LEAD])]
    for user in ("pa_a1", "leader", "admin"):
        with pytest.raises(ApiError) as info:
            as_user(user).call("chat_ask", rollback=True, setup=removed, p_lead_id=LEAD, p_question="Anything?",
                               p_client_key=key())
        assert info.value.message == "not_found"
        with pytest.raises(ApiError):
            as_user(user).call("chat_open", rollback=True, setup=removed, p_lead_id=LEAD)


@pytest.mark.parametrize("user", [None, "pa_disabled", "pa_left", "nobody", "outsider"])
def test_chat_functions_refuse_users_without_access(as_user, user):
    for fn, args in (("chat_ask", {"p_lead_id": LEAD, "p_question": "Hello there", "p_client_key": key()}),
                     ("chat_open", {"p_lead_id": LEAD}), ("chat_poll", {"p_request_id": 1}),
                     ("chat_clear", {"p_lead_id": LEAD})):
        with pytest.raises(ApiError) as info:
            as_user(user).call(fn, **args)
        assert info.value.sqlstate == "42501", (user, fn)


def test_chat_ask_masks_structured_pii_before_storage(as_user, world, su):
    api = as_user("pa_a1")
    for vector in VECTORS["vectors"] + VECTORS["chat_vectors"]:
        assert su.execute("select private.chat_mask_basic(%s)", [vector["input"]]).fetchone()[0] == \
            vector["expected"], vector["name"]
        with api.session(rollback=True) as conn:
            out = conn.execute("select api.chat_ask(%s, %s, %s)", [LEAD, vector["input"], key()]).fetchone()[0]
            conn.execute("reset role")
            stored = conn.execute("select question from private.chat_request where request_id = %s",
                                  [out["request_id"]]).fetchone()[0]
        assert stored == vector["expected"], vector["name"]


def test_chat_ask_question_length_and_control_chars(as_user, su):
    for bad in ("x", "  x  ", "", "\n\n", "y" * 501, None):
        expect_error("invalid_argument", ask, as_user, "pa_a1", question=bad)
    out = ask(as_user, "pa_a1", question="  What\tis \x01the\x7f   plan?\r\n\r\n\r\n\r\nAnd   the fee? ​ ")
    assert row(su, out["request_id"])["question"] == "What is the plan?\n\nAnd the fee?"
    su.execute("delete from private.chat_request")
    out = ask(as_user, "pa_a1", question="z" * 500)
    assert len(row(su, out["request_id"])["question"]) == 500
    expect_error("invalid_argument", as_user("pa_a1").call, "chat_ask", p_lead_id=LEAD, p_question="Hello",
                 p_client_key=None)
    expect_error("invalid_argument", as_user("pa_a1").call, "chat_ask", p_lead_id="bad id!",
                 p_question="Hello", p_client_key=key())


def test_chat_ask_same_client_key_returns_same_request(as_user, su):
    k = key()
    first = ask(as_user, "pa_a1", client_key=k)
    again = ask(as_user, "pa_a1", client_key=k, question="A different wording")
    assert again["request_id"] == first["request_id"] and again["state"] == "queued"
    assert su.execute("select count(*) from private.chat_request").fetchone()[0] == 1
    assert usage(su)["asked"] == 1 and len(logs(su, "chat_ask")) == 1
    # the key belongs to that lead
    expect_error("invalid_argument", ask, as_user, "pa_a1", LEAD2, client_key=k)
    # another user's key with the same value is theirs alone
    other = ask(as_user, "pa_a2", OTHER, client_key=k)
    assert other["request_id"] != first["request_id"]


def test_chat_ask_one_open_question_per_user(as_user, su):
    first = ask(as_user, "pa_a1", LEAD)
    second = ask(as_user, "pa_a1", LEAD2)
    assert second["request_id"] is None and second["state"] == "refused" and second["position"] is None
    assert second["status"]["reason"] == "one_at_a_time" and second["status"]["pending_lead_id"] == LEAD
    assert su.execute("select count(*) from private.chat_request").fetchone()[0] == 1
    assert logs(su, "chat_ask")[-1][2] == {"refused": "one_at_a_time"}
    finish_turn = claim(su)
    assert finish_turn["request_id"] == first["request_id"]
    assert finish(su, first["request_id"])
    assert ask(as_user, "pa_a1", LEAD2)["state"] == "queued"


def test_chat_ask_one_open_question_race_between_two_connections(db_url, world, su):
    """A second ask that passed the status check while the first was not yet committed meets the
    one-open-question index and comes back refused, not as an error."""
    user = world.users["pa_a1"]
    results: dict[str, object] = {}
    with psycopg.connect(db_url, autocommit=True) as c1, psycopg.connect(db_url, autocommit=True) as c2:
        with c1.transaction():
            insert_turn(c1, user.user_id, LEAD, state="queued", question="First question here")

            def second():
                results["second"] = Api(c2, user).call("chat_ask", p_lead_id=LEAD2, p_question="Second one here",
                                                       p_client_key=key())

            thread = threading.Thread(target=second)
            thread.start()
            thread.join(1.0)
            assert thread.is_alive(), "the second ask should wait on the first one's open row"
        thread.join(10)
    assert results["second"]["state"] == "refused" and results["second"]["request_id"] is None
    assert results["second"]["status"]["reason"] == "one_at_a_time"
    assert results["second"]["status"]["pending_lead_id"] == LEAD
    assert su.execute("select count(*) from private.chat_request").fetchone()[0] == 1
    assert logs(su, "chat_ask")[-1][2] == {"refused": "one_at_a_time"}
    assert usage(su)["refused"] == 1


def test_chat_refused_ask_stores_no_question_and_logs_reason(as_user, su):
    su.execute(*status_row(on=False))
    out = ask(as_user, "pa_a1", question="mail someone@example.com about it")
    assert out == {"request_id": None, "state": "refused", "position": None, "status": out["status"]}
    assert out["status"]["available"] is False and out["status"]["reason"] == "off"
    assert su.execute("select count(*) from private.chat_request").fetchone()[0] == 0
    assert usage(su)["refused"] == 1 and usage(su)["asked"] == 0
    assert su.execute("select count(*) from private.chat_user_day").fetchone()[0] == 0
    (entry,) = logs(su, "chat_ask")
    assert entry[1:] == (LEAD, {"refused": "off"}, 0)
    assert "example" not in json.dumps(entry[2])


def test_chat_thread_cap_100_turns(as_user, world, su):
    uid = world.users["pa_a1"].user_id
    ids = [insert_turn(su, uid, LEAD) for _ in range(100)]
    other = [insert_turn(su, uid, LEAD2) for _ in range(3)]
    out = ask(as_user, "pa_a1")
    left = [r[0] for r in su.execute(
        "select request_id from private.chat_request where user_id = %s and lead_id = %s order by request_id",
        [uid, LEAD]).fetchall()]
    assert len(left) == 100 and ids[0] not in left and left[-1] == out["request_id"] and ids[1] in left
    assert su.execute("select count(*) from private.chat_request where lead_id = %s", [LEAD2]).fetchone()[0] == 3
    assert other


def test_chat_maintenance_refuses_writes(as_user, su):
    setup = [flag("maintenance", True)]
    for fn, args in (("chat_ask", {"p_lead_id": LEAD, "p_question": "Hello there", "p_client_key": key()}),
                     ("chat_clear", {"p_lead_id": LEAD})):
        with pytest.raises(ApiError) as info:
            as_user("pa_a1").call(fn, rollback=True, setup=setup, **args)
        assert info.value.message == "maintenance"
    # reading still works
    assert as_user("pa_a1").call("chat_open", rollback=True, setup=setup, p_lead_id=LEAD)["turns"] == []


def test_chat_rate_limits(as_user, world, su):
    su.execute(*status_row(on=False))  # refused asks still count against the hourly limit
    for _ in range(10):
        assert ask(as_user, "pa_a1")["state"] == "refused"
    err = expect_error("rate_limited", ask, as_user, "pa_a1")
    assert err.sqlstate == "PT429"
    uid = world.users["pa_a1"].user_id
    out_id = insert_turn(su, uid, LEAD)
    su.execute("insert into private.rate_counter (user_id, action, minute, n) "
               "values (%s, 'chat_poll', date_trunc('minute', now()), 1199)", [uid])
    as_user("pa_a1").call("chat_poll", p_request_id=out_id)  # the 1,200th in the hour
    expect_error("rate_limited", as_user("pa_a1").call, "chat_poll", p_request_id=out_id)
    su.execute("insert into private.rate_counter (user_id, action, minute, n) "
               "values (%s, 'chat_read', date_trunc('minute', now()), 300)", [uid])
    expect_error("rate_limited", as_user("pa_a1").call, "chat_open", p_lead_id=LEAD)
    expect_error("rate_limited", as_user("pa_a1").call, "chat_clear", p_lead_id=LEAD)
    assert su.execute("select per_hour from private.rate_limit where action in ('chat', 'chat_poll', 'chat_read') "
                      "order by action").fetchall() == [(10,), (1200,), (300,)]


# ---------------------------------------------------------------------------
# api.chat_poll and api.chat_open
# ---------------------------------------------------------------------------


def test_chat_poll_returns_the_turn_and_status(as_user, su):
    out = ask(as_user, "pa_a1")
    poll = as_user("pa_a1").call("chat_poll", p_request_id=out["request_id"])
    assert set(poll) == {"request_id", "asked_at", "question", "state", "progress", "progress_at",
                         "progress_detail", "answer", "fail_reason", "finished_at", "waited_s", "position", "status"}
    assert poll["state"] == "queued" and poll["position"] == 0 and poll["answer"] is None
    claim(su)
    poll = as_user("pa_a1").call("chat_poll", p_request_id=out["request_id"])
    assert poll["state"] == "running" and poll["progress"] == "reading" and poll["position"] is None
    for bad in (0, -5, None):
        expect_error("invalid_argument", as_user("pa_a1").call, "chat_poll", p_request_id=bad)
    expect_error("not_found", as_user("pa_a1").call, "chat_poll", p_request_id=out["request_id"] + 1000)
    assert logs(su, "chat_read") == []  # polls are not logged


def test_chat_poll_other_users_request_not_found(as_user, su):
    out = ask(as_user, "pa_a1")
    # mgr_a may open the lead, but the question is pa_a1's; leadership and admin likewise
    for user in ("pa_a2", "mgr_a", "leader", "admin", "pa_b1"):
        expect_error("not_found", as_user(user).call, "chat_poll", p_request_id=out["request_id"])


def test_chat_poll_after_lead_reassigned_not_found(as_user, world, su):
    out = ask(as_user, "pa_a1")
    moved = [("update private.lead set owner_person_id = %s, manager_person_id = %s where lead_id = %s",
              [world.person_ids["pa_b1"], world.person_ids["mgr_b"], LEAD])]
    with pytest.raises(ApiError) as info:
        as_user("pa_a1").call("chat_poll", rollback=True, setup=moved, p_request_id=out["request_id"])
    assert info.value.message == "not_found"
    with pytest.raises(ApiError):
        as_user("pa_a1").call("chat_open", rollback=True, setup=moved, p_lead_id=LEAD)


def test_chat_open_shape_and_pending(as_user, su):
    empty = as_user("pa_a1").call("chat_open", p_lead_id=LEAD)
    assert set(empty) == {"status", "keep_days", "turns", "more", "pending"}
    assert empty["turns"] == [] and empty["more"] is False and empty["pending"] is None
    assert empty["keep_days"] == 30 and empty["status"]["available"] is True
    out = ask(as_user, "pa_a1")
    opened = as_user("pa_a1").call("chat_open", p_lead_id=LEAD)
    assert opened["pending"]["request_id"] == out["request_id"]
    assert [t["request_id"] for t in opened["turns"]] == [out["request_id"]]
    # the thread on another lead holds nothing of it
    assert as_user("pa_a1").call("chat_open", p_lead_id=LEAD2)["pending"] is None
    su.execute(*status_row(keep_days=1000))
    assert as_user("pa_a1").call("chat_open", p_lead_id=LEAD)["keep_days"] == 30
    su.execute(*status_row(keep_days=...))
    assert as_user("pa_a1").call("chat_open", p_lead_id=LEAD)["keep_days"] == 30
    su.execute(*status_row(keep_days=14))
    assert as_user("pa_a1").call("chat_open", p_lead_id=LEAD)["keep_days"] == 14


def test_chat_open_logs_only_when_turns_returned(as_user, world, su):
    as_user("pa_a1").call("chat_open", p_lead_id=LEAD)
    assert logs(su, "chat_read") == []
    insert_turn(su, world.users["pa_a1"].user_id, LEAD)
    as_user("pa_a1").call("chat_open", p_lead_id=LEAD)
    assert logs(su, "chat_read") == [(world.users["pa_a1"].user_id, LEAD, {"page": False}, 1)]


def test_chat_open_pages_with_p_before(as_user, world, su):
    uid = world.users["pa_a1"].user_id
    ids = [insert_turn(su, uid, LEAD, text=f"Answer {n}") for n in range(23)]
    insert_turn(su, world.users["mgr_a"].user_id, LEAD)  # someone else's turn on the same lead
    page1 = as_user("pa_a1").call("chat_open", p_lead_id=LEAD)
    assert [t["request_id"] for t in page1["turns"]] == ids[::-1][:10] and page1["more"] is True
    page2 = as_user("pa_a1").call("chat_open", p_lead_id=LEAD, p_before=page1["turns"][-1]["request_id"])
    assert [t["request_id"] for t in page2["turns"]] == ids[::-1][10:20] and page2["more"] is True
    page3 = as_user("pa_a1").call("chat_open", p_lead_id=LEAD, p_before=page2["turns"][-1]["request_id"])
    assert [t["request_id"] for t in page3["turns"]] == ids[::-1][20:] and page3["more"] is False
    assert logs(su, "chat_read")[1][2] == {"page": True}
    expect_error("invalid_argument", as_user("pa_a1").call, "chat_open", p_lead_id=LEAD, p_before=0)
    turn = page1["turns"][0]
    assert set(turn) == {"request_id", "asked_at", "question", "state", "progress", "progress_at",
                         "progress_detail", "answer", "fail_reason", "finished_at", "waited_s"}
    assert turn["answer"] == {"text": "Answer 22"}


def test_chat_open_threads_are_asker_only(as_user, world, su):
    insert_turn(su, world.users["pa_a1"].user_id, LEAD, text="Only for the advisor")
    for user in ("mgr_a", "leader", "admin"):
        assert as_user(user).call("chat_open", p_lead_id=LEAD)["turns"] == []


# ---------------------------------------------------------------------------
# api.chat_clear
# ---------------------------------------------------------------------------


def test_chat_clear_deletes_only_the_callers_finished_turns_on_that_lead(as_user, world, su):
    a1, mgr = world.users["pa_a1"].user_id, world.users["mgr_a"].user_id
    mine = [insert_turn(su, a1, LEAD) for _ in range(3)] + [insert_turn(su, a1, LEAD, state="failed")]
    open_one = insert_turn(su, a1, LEAD, state="queued")
    theirs = insert_turn(su, mgr, LEAD)  # another user's thread on the same lead
    elsewhere = insert_turn(su, a1, LEAD2)  # the caller's thread on another lead
    su.execute("insert into private.chat_usage (day, asked, ran) values ('2026-12-02', 7, 5)")
    su.execute("insert into private.chat_user_day (user_id, day, asked, ran) values (%s, '2026-12-02', 7, 5)", [a1])
    before = (usage(su), su.execute("select * from private.chat_user_day").fetchall())

    out = as_user("pa_a1").call("chat_clear", p_lead_id=LEAD)
    assert out == {"ok": True, "deleted": 4}
    left = {r[0] for r in su.execute("select request_id from private.chat_request").fetchall()}
    assert left == {open_one, theirs, elsewhere} and not left & set(mine)
    assert logs(su, "chat_clear") == [(a1, LEAD, None, 4)]
    assert (usage(su), su.execute("select * from private.chat_user_day").fetchall()) == before
    opened = as_user("pa_a1").call("chat_open", p_lead_id=LEAD)
    assert [t["request_id"] for t in opened["turns"]] == [open_one]  # only the open turn stays
    su.execute("delete from private.chat_request where request_id = %s", [open_one])
    assert as_user("pa_a1").call("chat_open", p_lead_id=LEAD)["turns"] == []
    assert as_user("pa_a1").call("chat_clear", p_lead_id=LEAD) == {"ok": True, "deleted": 0}
    assert as_user("mgr_a").call("chat_open", p_lead_id=LEAD)["turns"][0]["request_id"] == theirs


def test_chat_clear_running_turn_survives(as_user, su):
    out = ask(as_user, "pa_a1")
    claim(su)
    assert as_user("pa_a1").call("chat_clear", p_lead_id=LEAD) == {"ok": True, "deleted": 0}
    assert row(su, out["request_id"])["state"] == "running"


# ---------------------------------------------------------------------------
# private.chat_status
# ---------------------------------------------------------------------------


def status_of(as_user, *setup, user="pa_a1"):
    return as_user(user).call("chat_open", rollback=True, setup=list(setup), p_lead_id=LEAD)["status"]


def test_chat_status_shape_when_open(as_user):
    s = status_of(as_user)
    # transcripts: 20261214002100 (false while the flag chat_transcripts has use off)
    assert s == {"available": True, "reason": None, "until": None, "opens_at": None, "user_left_today": 20,
                 "user_day_max": 20, "typical_wait_s": None, "pending_lead_id": None, "transcripts": False}


@pytest.mark.parametrize("setup,reason", [
    ([flag("chat_roles", ["leadership"])], "role"),
    ([flag("chat_roles", [])], "role"),
    ([flag("chat_roles", "pa")], "role"),
    ([("delete from private.app_flag where name = 'chat_roles'", [])], "role"),
    ([("delete from private.sync_state where lane = 'analysis' and source = 'chat'", [])], "off"),
    ([status_row(on=False)], "off"),
    ([status_row(on="true")], "off"),
    ([clock("2026-12-02T07:59:00+05:30")], "hours"),
    ([clock("2026-12-02T22:00:00+05:30"), status_row(beat_at="2026-12-02T21:59:59+05:30")], "hours"),
    ([clock("2026-12-02T21:58:00+05:30"), status_row(beat_at="2026-12-02T21:57:59+05:30")], "closing"),
    ([status_row(beat_at="2026-12-02T11:57:59+05:30")], "worker_down"),
    ([status_row(beat_at=...)], "worker_down"),
    ([status_row(beat_at="not a time")], "worker_down"),
    ([status_row(reason="floor", until="2026-12-07T09:31:00+05:30")], "floor"),
    ([status_row(reason="paused", until="2026-12-02T12:30:00+05:30")], "paused"),
    ([status_row(reason="unread")], "unread"),
    ([status_row(reason="something_new")], "worker_down"),
    ([flag("codex_paused_until", "2026-12-02T13:00:00+05:30")], "paused"),
    ([flag("codex_paused_until", True)], "paused"),
    ([("insert into private.chat_usage (day, ran) values ('2026-12-02', 100)", [])], "day_cap"),
    ([status_row(day_max=0)], "day_cap"),
])
def test_chat_status_reasons(as_user, setup, reason):
    s = status_of(as_user, *setup)
    assert s["available"] is False and s["reason"] == reason


def at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def test_chat_status_times(as_user):
    s = status_of(as_user, clock("2026-12-02T07:00:00+05:30"))
    assert at(s["opens_at"]) == at("2026-12-02T08:00:00+05:30")  # 08:00 IST today
    s = status_of(as_user, clock("2026-12-02T22:30:00+05:30"), status_row(beat_at="2026-12-02T22:29:59+05:30"))
    assert at(s["opens_at"]) == at("2026-12-03T08:00:00+05:30")  # 08:00 IST tomorrow
    s = status_of(as_user, clock("2026-12-02T21:58:00+05:30"), status_row(beat_at="2026-12-02T21:57:59+05:30"))
    assert at(s["opens_at"]) == at("2026-12-03T08:00:00+05:30")
    s = status_of(as_user, status_row(reason="floor", until="2026-12-07T09:31:00+05:30"))
    assert at(s["until"]) == at("2026-12-07T09:31:00+05:30") and s["opens_at"] is None
    s = status_of(as_user, flag("codex_paused_until", "2026-12-02T13:00:00+05:30"))
    assert at(s["until"]) == at("2026-12-02T13:00:00+05:30")
    # a pause that has passed does not hold chat
    assert status_of(as_user, flag("codex_paused_until", "2026-12-02T11:00:00+05:30"))["available"] is True
    assert status_of(as_user, flag("codex_paused_until", None))["available"] is True
    s = status_of(as_user, ("insert into private.chat_usage (day, ran) values ('2026-12-02', 100)", []))
    assert at(s["opens_at"]) == at("2026-12-03T08:00:00+05:30")
    # a working day ends at work_stop and the last claim from the detail
    s = status_of(as_user, clock("2026-12-02T17:00:00+05:30"), status_row(
        work_stop="17:30", last_claim_at="16:59", beat_at="2026-12-02T16:59:59+05:30"))
    assert s["reason"] == "closing"


def test_chat_status_user_day_cap_and_busy(as_user, world, su):
    a1 = world.users["pa_a1"].user_id
    s = status_of(as_user, ("insert into private.chat_user_day (user_id, day, ran) values (%s, '2026-12-02', 20)",
                            [a1]))
    assert s["reason"] == "user_day_cap" and s["user_left_today"] == 0
    s = status_of(as_user, ("insert into private.chat_user_day (user_id, day, ran) values (%s, '2026-12-02', 4)",
                            [a1]))
    assert s["available"] is True and s["user_left_today"] == 16
    # yesterday's answers do not count
    s = status_of(as_user, ("insert into private.chat_user_day (user_id, day, ran) values (%s, '2026-12-01', 20)",
                            [a1]))
    assert s["available"] is True
    ask(as_user, "pa_a2", OTHER)
    assert status_of(as_user, status_row(queue_max=1))["reason"] == "busy"
    assert status_of(as_user)["available"] is True
    # someone else's open question counts against the day for everyone
    assert status_of(as_user, status_row(day_max=1))["reason"] == "day_cap"


def test_chat_status_never_widens_caps_from_detail(as_user, world):
    a1 = world.users["pa_a1"].user_id
    used = ("insert into private.chat_usage (day, ran) values ('2026-12-02', 100)", [])
    assert status_of(as_user, status_row(day_max=99999), used)["reason"] == "day_cap"
    assert status_of(as_user, status_row(day_max="5000"), used)["reason"] == "day_cap"
    mine = ("insert into private.chat_user_day (user_id, day, ran) values (%s, '2026-12-02', 20)", [a1])
    assert status_of(as_user, status_row(user_day_max=500), mine)["reason"] == "user_day_cap"
    assert status_of(as_user, status_row(user_day_max=500))["user_day_max"] == 20
    assert status_of(as_user, status_row(user_day_max=50))["user_day_max"] == 50


def test_chat_status_typical_wait(as_user, world, su):
    uid = world.users["mgr_a"].user_id
    for seconds in (20, 30, 40, 50):
        su.execute("""insert into private.chat_request (user_id, lead_id, client_key, question, state, progress,
                          answer, asked_at, finished_at)
                      values (%s, %s, %s, 'Earlier?', 'done', 'finished', '{"text": "x"}',
                              '2026-12-02T10:00:00+05:30', '2026-12-02T10:00:00+05:30'::timestamptz
                                                           + make_interval(secs => %s))""",
                   [uid, LEAD, uuid.uuid4(), seconds])
    assert status_of(as_user)["typical_wait_s"] is None  # fewer than 5 today
    su.execute("""insert into private.chat_request (user_id, lead_id, client_key, question, state, progress,
                      answer, asked_at, finished_at)
                  values (%s, %s, %s, 'Earlier?', 'done', 'finished', '{"text": "x"}',
                          '2026-12-02T10:00:00+05:30', '2026-12-02T10:01:00+05:30')""", [uid, LEAD, uuid.uuid4()])
    assert status_of(as_user)["typical_wait_s"] == 40


def test_chat_status_pending_lead_rechecked_for_scope(as_user, world, su):
    ask(as_user, "pa_a1")
    moved = ("update private.lead set owner_person_id = %s, manager_person_id = %s where lead_id = %s",
             [world.person_ids["pa_b1"], world.person_ids["mgr_b"], LEAD])
    s = as_user("pa_a1").call("chat_open", rollback=True, setup=[moved], p_lead_id=LEAD2)["status"]
    assert s["reason"] == "one_at_a_time" and s["pending_lead_id"] is None


# ---------------------------------------------------------------------------
# The worker's functions
# ---------------------------------------------------------------------------


def test_worker_chat_claim_returns_no_lead_or_user_id(as_user, world, su):
    out = ask(as_user, "pa_a1", question="mail someone@example.com about the fee")
    got = claim(su)
    assert got == {"request_id": out["request_id"], "question": "mail [EMAIL] about the fee", "question_masked": False}
    text = json.dumps(got)
    assert LEAD not in text and str(world.users["pa_a1"].user_id) not in text
    r = row(su, out["request_id"])
    assert (r["state"], r["progress"], r["worker_id"], r["attempts"]) == ("running", "reading", WORKER, 1)
    assert r["lease_until"] is not None and r["started_at"] is not None
    assert claim(su) is None  # nothing else queued


def test_worker_chat_claim_order_and_bounds(as_user, su):
    first = ask(as_user, "pa_a2", OTHER)
    second = ask(as_user, "pa_a1")
    assert claim(su)["request_id"] == first["request_id"]
    assert claim(su, "chat-worker-2")["request_id"] == second["request_id"]
    for args in ([None, 180, 180], ["", 180, 180], ["w" * 101, 180, 180], [WORKER, 29, 180], [WORKER, 601, 180],
                 [WORKER, 180, 29], [WORKER, 180, 901], [WORKER, None, 180]):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select worker.chat_claim(%s, %s, %s)", args)


def test_worker_chat_claim_expires_stale_questions_and_withholds_them(as_user, world, su):
    uid = world.users["pa_a1"].user_id
    old = insert_turn(su, uid, LEAD, state="queued", question="Old question with a Name in it", masked=False,
                      asked_at="2026-01-01T00:00:00+00:00")
    assert claim(su, queue_max=60) is None
    r = row(su, old)
    assert (r["state"], r["fail_reason"], r["question"], r["progress"]) == ("expired", "expired", "[withheld]",
                                                                            "finished")
    assert r["finished_at"] is not None and usage(su)["expired"] == 1


def test_worker_chat_set_question_is_fenced(as_user, su):
    out = ask(as_user, "pa_a1")
    rid = out["request_id"]
    assert worker(su, "select worker.chat_set_question(%s, %s, %s)", [rid, WORKER, "Masked text"]) is False
    claim(su)
    assert worker(su, "select worker.chat_set_question(%s, %s, %s)", [rid, "someone-else", "Masked"]) is False
    assert worker(su, "select worker.chat_set_question(%s, %s, %s)", [rid, WORKER, "What did we promise [NAME]?"])
    r = row(su, rid)
    assert r["question"] == "What did we promise [NAME]?" and r["question_masked"] is True
    for bad in ("", "x" * 601, None):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select worker.chat_set_question(%s, %s, %s)", [rid, WORKER, bad])


def test_worker_chat_heartbeat(as_user, su):
    rid = ask(as_user, "pa_a1")["request_id"]
    assert worker(su, "select worker.chat_heartbeat(%s, %s, 60)", [rid, WORKER]) == \
        {"held": False, "cancel_requested": False}
    claim(su, lease=30)
    before = row(su, rid)
    out = worker(su, "select worker.chat_heartbeat(%s, %s, 300, 'asking', %s)",
                 [rid, WORKER, Jsonb({"calls": 6, "items": 14, "promises": 2, "group_leads": 46})])
    assert out == {"held": True, "cancel_requested": False}
    after = row(su, rid)
    assert after["lease_until"] > before["lease_until"] and after["progress"] == "asking"
    assert after["progress_detail"] == {"calls": 6, "items": 14, "promises": 2, "group_leads": 46}
    poll = as_user("pa_a1").call("chat_poll", p_request_id=rid)
    assert poll["progress"] == "asking" and poll["progress_detail"]["calls"] == 6
    # lease only: progress and its time stay
    worker(su, "select worker.chat_heartbeat(%s, %s, 300)", [rid, WORKER])
    assert row(su, rid)["progress_at"] == after["progress_at"]
    for args in ([rid, WORKER, 29, None, None], [rid, WORKER, 60, "finished", None],
                 [rid, WORKER, 60, "queued", None], [rid, WORKER, 60, None, Jsonb([1])],
                 [rid, WORKER, 60, None, Jsonb({"x": "y" * 600})]):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select worker.chat_heartbeat(%s, %s, %s, %s, %s)", args)


def test_chat_finish_fenced_and_counts(as_user, world, su):
    out = ask(as_user, "pa_a1")
    rid = out["request_id"]
    assert finish(su, rid) is False  # not claimed yet
    claim(su)
    worker(su, "select worker.chat_set_question(%s, %s, %s)", [rid, WORKER, "What did we promise this lead?"])
    run = {"model": "test-model", "prompt_version": "chat-test", "seconds": 31.24, "input_tokens": 7000,
           "cached_input_tokens": 1000, "output_tokens": 600, "reasoning_tokens": 900, "ran_model": True}
    assert finish(su, rid, worker_id="someone-else", run=run) is False
    answer = {"text": "You promised a brochure.", "not_in_record": False, "coverage": "partial",
              "citations": [{"ref": "P1"}, {"ref": "C1"}]}
    assert finish(su, rid, answer=answer, run=run) is True
    assert finish(su, rid, answer=answer, run=run) is False  # once only
    r = row(su, rid)
    assert (r["state"], r["progress"], r["answer"], r["fail_reason"], r["run"]) == ("done", "finished", answer,
                                                                                   None, run)
    assert r["question"] == "What did we promise this lead?"
    u = usage(su)
    assert (u["asked"], u["ran"], u["failed"], u["input_tokens"], u["cached_input_tokens"], u["output_tokens"],
            u["reasoning_tokens"], float(u["seconds"])) == (1, 1, 0, 7000, 1000, 600, 900, 31.2)
    assert su.execute("select asked, ran from private.chat_user_day").fetchall() == [(1, 1)]
    (entry,) = logs(su, "chat_answer")
    assert entry == (world.users["pa_a1"].user_id, LEAD,
                     {"request_id": rid, "state": "done", "fail_reason": None, "citations": 2, "coverage": "partial"},
                     1)
    poll = as_user("pa_a1").call("chat_poll", p_request_id=rid)
    assert poll["state"] == "done" and poll["answer"] == answer and "run" not in poll
    assert ask(as_user, "pa_a1")["state"] == "queued"  # one at a time is over


def test_chat_finish_failed_without_model_and_withheld_question(as_user, su):
    rid = ask(as_user, "pa_a1", question="Tell me what Someone said")["request_id"]
    claim(su)
    assert finish(su, rid, state="failed", reason="masking_refused", run={"ran_model": False}) is True
    r = row(su, rid)
    assert (r["state"], r["fail_reason"], r["answer"], r["question"]) == ("failed", "masking_refused", None,
                                                                          "[withheld]")
    u = usage(su)
    assert (u["ran"], u["failed"]) == (0, 1)
    assert su.execute("select ran from private.chat_user_day").fetchone()[0] == 0


@pytest.mark.parametrize("state,answer,reason,run", [
    ("cancelled", None, "x", None),
    ("done", None, None, None),
    ("done", [1], None, None),
    ("done", {"text": "ok"}, "timeout", None),
    ("failed", None, None, None),
    ("failed", None, "Bad Reason", None),
    ("failed", {"text": "x"}, "timeout", None),
    ("failed", None, "timeout", [1]),
    ("failed", None, "timeout", {"blob": "x" * 1100}),
])
def test_chat_finish_refuses_bad_arguments(as_user, su, state, answer, reason, run):
    rid = ask(as_user, "pa_a1")["request_id"]
    claim(su)
    with pytest.raises(psycopg.errors.InvalidParameterValue):
        worker(su, "select worker.chat_finish(%s, %s, %s, %s, %s, %s)",
               [rid, WORKER, state, None if answer is None else Jsonb(answer), reason,
                None if run is None else Jsonb(run)])
    assert row(su, rid)["state"] == "running"


def test_chat_finish_bad_answer_size_refused(as_user, su):
    rid = ask(as_user, "pa_a1")["request_id"]
    claim(su)
    with pytest.raises(psycopg.errors.InvalidParameterValue):
        finish(su, rid, answer={"text": "x" * 17000})


def test_chat_reclaim_and_expiry(as_user, world, su):
    a1, a2 = world.users["pa_a1"].user_id, world.users["pa_a2"].user_id
    running = ask(as_user, "pa_a1")["request_id"]
    claim(su)
    su.execute("update private.chat_request set lease_until = now() - interval '1 second' where request_id = %s",
               [running])
    stale = insert_turn(su, a2, OTHER, state="queued", masked=False, asked_at="2026-01-01T00:00:00+00:00")
    fresh = insert_turn(su, world.users["mgr_a"].user_id, LEAD2, state="queued")
    out = worker(su, "select worker.chat_reclaim()")
    assert out == {"failed": 1, "expired": 1, "ran": 0}  # the lost run had only reached reading
    r = row(su, running)
    assert (r["state"], r["fail_reason"], r["question"], r["progress"]) == ("failed", "worker_lost", "[withheld]",
                                                                            "finished")
    r = row(su, stale)
    assert (r["state"], r["fail_reason"], r["question"]) == ("expired", "expired", "[withheld]")
    assert row(su, fresh)["state"] == "queued"
    u = usage(su)
    assert (u["failed"], u["expired"]) == (1, 1)
    assert worker(su, "select worker.chat_reclaim()") == {"failed": 0, "expired": 0, "ran": 0}
    # the lost worker's late writes change nothing
    assert finish(su, running) is False
    assert worker(su, "select worker.chat_heartbeat(%s, %s, 60)", [running, WORKER])["held"] is False
    assert a1


def test_prune_chat_bounds_and_counts(as_user, world, su):
    uid = world.users["pa_a1"].user_id
    old_done = insert_turn(su, uid, LEAD, asked_at="2026-11-01T10:00:00+05:30")
    keep_done = insert_turn(su, uid, LEAD2, asked_at="2026-11-25T10:00:00+05:30")
    old_open = insert_turn(su, world.users["pa_a2"].user_id, OTHER, state="queued",
                           asked_at="2026-11-01T10:00:00+05:30")
    su.execute("insert into private.chat_user_day (user_id, day, asked) values (%s, '2026-10-01', 1), "
               "(%s, '2026-11-20', 1)", [uid, uid])
    su.execute("insert into private.chat_usage (day, asked) values ('2025-10-01', 1), ('2026-11-20', 1)")
    for bad in ("2", "91", "null"):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, f"select worker.prune_chat({bad}::integer)")
    assert su.execute("select count(*) from private.chat_request").fetchone()[0] == 3
    out = worker(su, "select worker.prune_chat(14)")
    # chat_group_cache: 20261214002100 (the group figures' cache, nothing cached here)
    assert out == {"chat_request": 1, "chat_user_day": 1, "chat_usage": 1, "chat_group_cache": 0}
    left = {r[0] for r in su.execute("select request_id from private.chat_request").fetchall()}
    assert left == {keep_done, old_open} and old_done not in left
    assert worker(su, "select worker.prune_chat(90)") == {"chat_request": 0, "chat_user_day": 0, "chat_usage": 0,
                                                         "chat_group_cache": 0}


def test_chat_finish_is_only_for_the_worker(as_user):
    for fn in ("worker.chat_finish(1, 'w', 'done', '{}', null, null)", "worker.chat_claim('w', 60, 60)",
               "worker.chat_context(1, 'w', '{}')", "worker.prune_chat(14)"):
        with pytest.raises(ApiError) as info:
            as_user("admin").query(f"select {fn}")
        assert info.value.sqlstate == "42501"


# ---------------------------------------------------------------------------
# Isolation: worker.chat_context
# ---------------------------------------------------------------------------

MARK_LEADS = {LEAD: "Alphamark", OTHER: "Bravomark", FOREIGN: "Charliemark", LEAD2: "Deltamark"}


def mark(conn: psycopg.Connection, lead: str, tag: str) -> None:
    """Put the tag into every text column of the lead's rows that the context could read."""
    call_id = f"C-{lead}-1"
    conn.execute(
        """update private.lead_insight
              set card = card || %s,
                  not_enrolled = %s
            where lead_id = %s""",
        [Jsonb({"situation": f"situation {tag}",
                "story": {"text": f"story {tag}", "what_changed": f"changed {tag}", "as_of_call_id": call_id,
                          "stale": False},
                "call_summaries": [{"call_id": call_id, "started_at": "2026-11-03T10:00:00+05:30",
                                    "summary": f"summary {tag}"}]}),
         Jsonb({"side": "lead", "lead_reason": "OBJ_C01", "reasoning": f"reasoning {tag}", "confidence": "high",
                "as_of_call_id": call_id}),
         lead])
    conn.execute("update private.call_analysis set card = %s where call_id = %s",
                 [Jsonb({"summary": f"analysis {tag}"}), call_id])
    conn.execute(
        """insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind, category, quote, what,
               method, source, detail)
           values (%s, %s, %s, '2026-11-03T10:00+05:30', 'motivation', 'MOT_C01', %s, %s, 'fixture', 'stated', '{}'),
                  (%s, %s, %s, '2026-11-03T10:00+05:30', 'gap', 'GAP_C01', %s, %s, 'fixture', 'stated', '{}'),
                  (%s, %s, %s, '2026-11-03T10:00+05:30', 'gap', 'GAP_C02', %s, %s, 'fixture', 'ai_assessed', '{}')""",
        [f"{lead}-m-{tag}", lead, call_id, f"quote {tag}", f"what {tag}",
         f"{lead}-g-{tag}", lead, call_id, f"gap quote {tag}", f"gap what {tag}",
         f"{lead}-a-{tag}", lead, call_id, f"assessed quote {tag}", f"assessed what {tag}"])
    conn.execute(
        """insert into private.objection_exchange (exchange_id, lead_id, call_id, persona_code, objection_theme,
               lead_quote, advisor_reply_summary, advisor_turn, outcome)
           values (%s, %s, %s, 'P01', 'OBJ_C02', %s, %s, %s, 'advanced')""",
        [f"X-{lead}-{tag}", lead, call_id, f"lead quote {tag}", f"reply {tag}", f"turn {tag}"])
    conn.execute(
        """insert into private.advisor_factor (factor_id, lead_id, call_id, call_started_at, category, what, quote,
               quote_speaker)
           values (%s, %s, %s, '2026-11-03T10:00:00+05:30', 'ADV_C01', %s, %s, 'advisor')""",
        [f"F-{lead}-{tag}", lead, call_id, f"factor {tag}", f"factor quote {tag}"])
    conn.execute(
        """insert into private.activity_event (source, source_id, lead_id, occurred_at, kind, title)
           values ('salesforce', %s, %s, '2026-11-20T10:00:00+05:30', 'status_change', %s),
                  ('salesforce', %s, %s, '2026-11-21T10:00:00+05:30', 'owner_change', %s)""",
        [f"S-{lead}-{tag}", lead, f"status {tag}", f"O-{lead}-{tag}", lead, f"owner {tag}"])
    conn.execute("update private.promise set what = %s where lead_id = %s", [f"promise {tag}", lead])


def all_lead_ids(conn) -> list[str]:
    return [r[0] for r in conn.execute("select lead_id from private.lead").fetchall()]


@pytest.mark.parametrize("user", ["pa_a1", "mgr_a", "leader"])
def test_chat_context_holds_only_the_request_lead(su, world, user):
    with su.transaction(force_rollback=True):
        for lead, tag in MARK_LEADS.items():
            mark(su, lead, tag)
        with acting(su, world.users[user]) as conn:
            out = conn.execute("select api.chat_ask(%s, %s, %s)", [LEAD, "What happened so far?", key()]).fetchone()[0]
        got = claim(su)
        assert got["request_id"] == out["request_id"]
        ctx = context(su, out["request_id"])
    text = json.dumps(ctx)
    assert set(ctx) == {"today", "lead", "persona", "story", "calls", "items", "promises", "exchanges",
                        "not_enrolled", "skill_gaps", "dials", "activity", "playbook", "turns"}
    # this lead's own text is there
    for piece in ("story Alphamark", "summary Alphamark", "what Alphamark", "quote Alphamark", "promise Alphamark",
                  "lead quote Alphamark", "reply Alphamark", "reasoning Alphamark", "factor Alphamark",
                  "status Alphamark", "gap what Alphamark"):
        assert piece in text, piece
    # no other lead's marker and no other lead's id, anywhere
    for tag in ("Bravomark", "Charliemark", "Deltamark"):
        assert tag not in text, tag
    for lead_id in all_lead_ids(su):
        if lead_id != LEAD:
            assert f'"{lead_id}' not in text and f"{lead_id}-" not in text.replace(f"{LEAD}-", ""), lead_id
    # never the lead id itself as a value, the user, the CRM id, the city or people's names
    assert f'"{LEAD}"' not in text and str(world.users[user].user_id) not in text
    assert "00Q" not in text and "Sample City" not in text and "Fixture Advisor" not in text
    assert "Fixture Manager" not in text and "owner Alphamark" not in text  # an owner change's title is left out
    assert "turn Alphamark" not in text and "factor quote Alphamark" not in text  # advisor turn and factor quotes
    assert "assessed quote Alphamark" not in text  # an ai_assessed gap is only a skill gap line
    assert "group" not in ctx
    assert ctx["lead"]["asker_is_owner"] is (user == "pa_a1")
    assert all(c["by_asker"] is (user == "pa_a1") for c in ctx["calls"])


def test_chat_context_shape_and_caps(su, world):
    with su.transaction(force_rollback=True):
        mark(su, LEAD, "Alphamark")
        with acting(su, world.users["pa_a1"]) as conn:
            out = conn.execute("select api.chat_ask(%s, %s, %s)", [LEAD, "What happened so far?", key()]).fetchone()[0]
        claim(su)
        ctx = context(su, out["request_id"])
    assert ctx["today"] == "2026-12-02"
    assert len(ctx["calls"]) == 12  # the lead has 62 stored calls; the newest 12
    assert ctx["lead"]["calls_dialled"] == 3 and ctx["lead"]["experience_band"] == "3-5 years"
    assert set(ctx["lead"]) == {"status_bucket", "lead_status", "stage", "enrolled", "prior_customer", "entry_date",
                                "sale_date", "experience_band", "role_domain", "course", "channel", "calls_dialled",
                                "calls_connected", "first_call_at", "last_call_at", "last_connected_at",
                                "followup_on", "recontact_on", "todo_state", "todo_reason", "promise_due",
                                "asker_is_owner"}
    assert ctx["persona"]["code"] == "P02" and ctx["persona"]["name"] == "Fixture persona 2"
    assert ctx["story"]["text"] == "story Alphamark" and ctx["story"]["situation"] is None
    one = next(c for c in ctx["calls"] if c["call_id"] == f"C-{LEAD}-1")
    assert one["summary"] == "summary Alphamark" and one["call_no"] == 1
    item = next(i for i in ctx["items"] if i["item_id"] == f"{LEAD}-o1")
    assert item["call_no"] == 1 and item["kind"] == "objection" and item["category"] == "OBJ_C02"
    assert item["label"] is None  # no label for that code in the fixture
    assert next(i for i in ctx["items"] if i["category"] == "PAIN_C01")["label"] == "Fixture pain one"
    assert all(i["source"] in ("stated", "confirmed_summary") for i in ctx["items"])
    assert ctx["promises"][0]["what"] == "promise Alphamark" and ctx["promises"][0]["state"] == "open"
    assert ctx["exchanges"][0]["objection_theme"] in ("OBJ_C01", "OBJ_C02")
    assert ctx["not_enrolled"]["reasoning"] == "reasoning Alphamark"
    assert ctx["not_enrolled"]["advisor_factors"][0]["what"] == "factor Alphamark"
    assert {g["source"] for g in ctx["skill_gaps"]["gaps"]} == {"self_stated", "ai_assessed"}
    assert set(ctx["dials"]) == {"listed", "last_dial_at", "dialled_7d", "connected_7d"}
    assert [a["kind"] for a in ctx["activity"]][:2] == ["owner_change", "status_change"]
    assert ctx["activity"][0]["title"] is None
    pb = ctx["playbook"]
    assert pb["persona_code"] == "P02" and pb["best_fit"] is False
    assert pb["how_to_sell"] == ["Fixture selling note 2"] and pb["confirm_by_asking"] == "Fixture confirm question 2"
    assert pb["snippets"] == []  # the active snippet is for P01
    assert ctx["turns"] == []


def test_chat_context_playbook_snippets_and_facts(su, world):
    with su.transaction(force_rollback=True):
        su.execute("update private.lead_persona set persona_code = 'P01' where lead_id = %s", [LEAD])
        su.execute("update private.lead_item set category = 'OBJ_C01' where item_id = %s", [f"{LEAD}-o1"])
        with acting(su, world.users["pa_a1"]) as conn:
            out = conn.execute("select api.chat_ask(%s, %s, %s)", [LEAD, "How should I open?", key()]).fetchone()[0]
        claim(su)
        ctx = context(su, out["request_id"])
    pb = ctx["playbook"]
    assert [s["text"] for s in pb["snippets"]] == ["Fixture snippet, active"]
    assert pb["snippets"][0]["facts"] == [{"fact_id": 9001, "topic": "fee_plan", "text": "Fixture fact, current"}]
    assert pb["approaches"][0]["approach_code"] == "APP_C01" and pb["approaches"][0]["approach_label"] == \
        "Fixture approach one"


def test_chat_context_turns_only_same_user_and_lead(su, world):
    a1, mgr = world.users["pa_a1"].user_id, world.users["mgr_a"].user_id
    with su.transaction(force_rollback=True):
        for n in range(5):
            insert_turn(su, a1, LEAD, text=f"Own answer {n}", question=f"Own question {n}")
        insert_turn(su, a1, LEAD, state="failed", question="Own failed question")
        insert_turn(su, mgr, LEAD, text="Manager answer", question="Manager question")
        insert_turn(su, a1, LEAD2, text="Other lead answer", question="Other lead question")
        with acting(su, world.users["pa_a1"]) as conn:
            out = conn.execute("select api.chat_ask(%s, %s, %s)", [LEAD, "And then?", key()]).fetchone()[0]
        claim(su)
        ctx = context(su, out["request_id"])
        assert worker(su, "select worker.chat_context(%s, %s, '{\"turns\": 0}')",
                      [out["request_id"], WORKER])["turns"] == []
        six = worker(su, "select worker.chat_context(%s, %s, '{\"turns\": 6}')", [out["request_id"], WORKER])
        for bad in ('{"turns": 7}', '{"turns": "3"}', '[]'):
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                worker(su, "select worker.chat_context(%s, %s, %s::jsonb)", [out["request_id"], WORKER, bad])
    assert ctx["turns"] == [{"question": f"Own question {n}", "answer": f"Own answer {n}"} for n in (2, 3, 4)]
    assert [t["question"] for t in six["turns"]] == [f"Own question {n}" for n in range(5)]
    text = json.dumps(ctx)
    assert "Manager" not in text and "Other lead" not in text and "failed" not in text


def test_chat_context_fence(as_user, su):
    rid = ask(as_user, "pa_a1")["request_id"]
    assert context(su, rid) is None  # not claimed
    claim(su)
    assert context(su, rid, worker_id="someone-else") is None
    assert row(su, rid)["state"] == "running"


@pytest.mark.parametrize("change,reason", [
    ("reassigned", "scope_lost"), ("disabled", "scope_lost"), ("left_hr", "scope_lost"),
    ("removed", "scope_lost"), ("role_off", "role"), ("chat_off", "role"),
])
def test_chat_context_rechecks_scope(su, world, change, reason):
    a1 = world.users["pa_a1"]
    changes = {
        "reassigned": ("update private.lead set owner_person_id = %s, manager_person_id = %s where lead_id = %s",
                       [world.person_ids["pa_b1"], world.person_ids["mgr_b"], LEAD]),
        "disabled": ("update private.app_user set disabled_by_admin = true, disabled_at = now() where user_id = %s",
                     [a1.user_id]),
        "left_hr": ("update private.person set is_active = false where email = %s", [a1.email]),
        "removed": ("update private.lead set removed_at = now() where lead_id = %s", [LEAD]),
        "role_off": FLAG_SQL, "chat_off": FLAG_SQL,
    }
    with su.transaction(force_rollback=True):
        with acting(su, a1) as conn:
            out = conn.execute("select api.chat_ask(%s, %s, %s)",
                               [LEAD, "Did Someone call back?", key()]).fetchone()[0]
        claim(su)
        if change == "role_off":
            su.execute(*flag("chat_roles", ["manager", "leadership", "admin"]))
        elif change == "chat_off":
            su.execute(*flag("chat_roles", []))
        else:
            su.execute(*changes[change])
        got = context(su, out["request_id"])
        r = row(su, out["request_id"])
        refused_logs = logs(su, "chat_answer")
        counted = usage(su)
        group = worker(su, "select worker.chat_group(%s, %s, '{}')", [out["request_id"], WORKER])
    assert got == {"refused": reason}
    assert (r["state"], r["fail_reason"], r["progress"], r["question"], r["answer"]) == (
        "refused", reason, "finished", "[withheld]", None)
    assert r["finished_at"] is not None
    assert len(refused_logs) == 1 and refused_logs[0][1] == LEAD
    assert refused_logs[0][2] == {"request_id": out["request_id"], "state": "refused", "fail_reason": reason}
    assert counted["refused"] == 1
    assert group is None  # the row is no longer running


def test_chat_context_refusal_keeps_a_masked_question(su, world):
    with su.transaction(force_rollback=True):
        with acting(su, world.users["pa_a1"]) as conn:
            out = conn.execute("select api.chat_ask(%s, %s, %s)", [LEAD, "Is the plan clear?", key()]).fetchone()[0]
        claim(su)
        worker(su, "select worker.chat_set_question(%s, %s, %s)", [out["request_id"], WORKER, "Is the plan clear?"])
        su.execute(*flag("chat_roles", []))
        assert context(su, out["request_id"]) == {"refused": "role"}
        assert row(su, out["request_id"])["question"] == "Is the plan clear?"


# ---------------------------------------------------------------------------
# Isolation: the group figures (private.chat_cohort, worker.chat_group)
# ---------------------------------------------------------------------------

BAND, DOMAIN_X, PERSONA = "Chat band", "Chat domain", "P09"


def peers(conn, n: int, *, start: int = 1, enrolled: bool = True, persona: str = PERSONA, band: str = BAND,
          domain: str = DOMAIN_X, items: bool = True, prior: bool = False, removed: bool = False,
          objection: str | None = None, motivation: str | None = None, exchange: str | None = None,
          outcome: str = "advanced", prefix: str = "CHP") -> list[str]:
    ids = []
    for i in range(start, start + n):
        lead_id = f"{prefix}-{i:03d}"
        ids.append(lead_id)
        conn.execute(
            """insert into private.lead (lead_id, status_bucket, stage, enrolled, prior_customer, entry_date,
                   sale_date, experience_band, role_domain, removed_at)
               values (%s, 'int', %s, %s, %s, '2026-09-01', %s, %s, %s, %s)""",
            [lead_id, "enrolled" if enrolled else "followup", enrolled, prior,
             "2026-09-21" if enrolled else None, band, domain, "2026-11-01" if removed else None])
        conn.execute("insert into private.lead_persona (lead_id, persona_code, method) values (%s, %s, 'fixture')",
                     [lead_id, persona])
        conn.execute(
            """insert into private.call (call_id, lead_id, started_at, connected, call_no)
               values (%s, %s, '2026-09-10T10:00:00+05:30', true, 1), (%s, %s, '2026-09-15T10:00:00+05:30', true, 2)""",
            [f"CC-{lead_id}-1", lead_id, f"CC-{lead_id}-2", lead_id])
        if items:
            conn.execute(
                """insert into private.lead_item (item_id, lead_id, call_id, kind, category, quote, method)
                   values (%s, %s, %s, 'pain', 'PAIN_C01', %s, 'fixture')""",
                [f"I-{lead_id}-p", lead_id, f"CC-{lead_id}-1", f"peer quote {lead_id}"])
            if objection:
                conn.execute(
                    """insert into private.lead_item (item_id, lead_id, call_id, kind, category, quote, method)
                       values (%s, %s, %s, 'objection', %s, %s, 'fixture')""",
                    [f"I-{lead_id}-o", lead_id, f"CC-{lead_id}-1", objection, f"peer objection {lead_id}"])
            if motivation:
                conn.execute(
                    """insert into private.lead_item (item_id, lead_id, call_id, kind, category, quote, method)
                       values (%s, %s, %s, 'motivation', %s, %s, 'fixture')""",
                    [f"I-{lead_id}-m", lead_id, f"CC-{lead_id}-1", motivation, f"peer motivation {lead_id}"])
        if exchange:
            conn.execute(
                """insert into private.objection_exchange (exchange_id, lead_id, call_id, objection_theme,
                       lead_quote, advisor_reply_summary, advisor_turn, outcome)
                   values (%s, %s, %s, %s, %s, %s, %s, %s)""",
                [f"EX-{lead_id}", lead_id, f"CC-{lead_id}-2", exchange, f"peer lead quote {lead_id}",
                 f"Peer reply summary {i:03d}", f"peer advisor turn {lead_id}", outcome])
    return ids


def make_target(conn, persona: str = PERSONA, band: str = BAND, domain: str = DOMAIN_X, suggested=None) -> None:
    conn.execute("update private.lead set experience_band = %s, role_domain = %s where lead_id = %s",
                 [band, domain, LEAD])
    conn.execute("update private.lead_persona set persona_code = %s, persona_suggested = %s where lead_id = %s",
                 [persona, suggested, LEAD])


def cohort(conn, lead: str = LEAD, p_min: int = 30, cell: int = 10):
    return conn.execute("select private.chat_cohort(%s, %s, %s)", [lead, p_min, cell]).fetchone()[0]


def test_chat_cohort_minimums_and_exclusions(su):
    with su.transaction(force_rollback=True):
        make_target(su)
        peers(su, 29)
        # never counted: not enrolled, prior customer, removed, erased, not analysed, the lead itself
        peers(su, 3, start=100, enrolled=False)
        peers(su, 1, start=200, prior=True)
        peers(su, 1, start=300, removed=True)
        erased = peers(su, 1, start=400)
        su.execute("insert into private.erasure_suppression (lead_id, requested_by) values (%s, 'fixture')",
                   [erased[0]])
        peers(su, 2, start=500, items=False)
        su.execute("update private.lead set enrolled = true where lead_id = %s", [LEAD])
        assert cohort(su) is None
        peers(su, 1, start=30)
        group = cohort(su)
        assert group["basis"] == {"kind": "persona_experience_role", "persona_code": PERSONA, "best_fit": False,
                                  "experience_band": BAND, "role_domain": DOMAIN_X, "leads": 30}
        assert group["leads"] == 30
        assert group["median_connected_calls_before_sale"] == 2 and group["median_days_entry_to_sale"] == 20
        assert group["pains"] == [{"code": "PAIN_C01", "label": "Fixture pain one", "leads": 30, "share": 1.0}]
        # with a larger minimum the group is gone; a larger cell drops the figures
        assert cohort(su, p_min=31) is None
        assert cohort(su, cell=31) is None


def test_chat_cohort_cells_under_the_minimum_are_dropped(su):
    with su.transaction(force_rollback=True):
        make_target(su)
        su.execute("update private.lead_item set category = 'OBJ_C01' where item_id = %s", [f"{LEAD}-o1"])
        su.execute("""insert into private.lead_item (item_id, lead_id, call_id, kind, category, quote, method)
                      values ('CHT-m', %s, %s, 'motivation', 'MOT_C02', 'target motivation', 'fixture')""",
                   [LEAD, f"C-{LEAD}-1"])
        peers(su, 12, objection="OBJ_C01", exchange="OBJ_C01")
        peers(su, 9, start=13, objection="OBJ_C02", motivation="MOT_C02", exchange="OBJ_C02", outcome="pushback")
        peers(su, 9, start=22, motivation="MOT_C03")
        # not enrolled leads of the same basis: only all_share counts them
        peers(su, 20, start=600, enrolled=False, objection="OBJ_C01")
        group = cohort(su)
    assert group["leads"] == 30
    assert [o["code"] for o in group["objections"]] == ["OBJ_C01"]
    assert group["objections"][0] == {"code": "OBJ_C01", "label": "Fixture objection one", "leads": 12,
                                      "share": 0.4, "advanced_share": 1.0}
    assert group["motivations"] == [] and len(group["pains"]) == 1
    # own rows: the lead's objection OBJ_C01 (12 peers) is kept, its motivation MOT_C02 (9 peers) is not
    assert group["own"] == [{"kind": "objection", "code": "OBJ_C01", "label": "Fixture objection one",
                             "leads": 12, "share": 0.4, "advanced_share": 1.0, "all_share": 0.64}]


def test_chat_cohort_basis_fallback_order(su):
    with su.transaction(force_rollback=True):
        make_target(su)
        peers(su, 30, domain="Another domain")
        assert cohort(su)["basis"]["kind"] == "persona_experience"
        su.execute("delete from private.lead where lead_id like 'CHP-%'")
        peers(su, 30, band="Another band")
        assert cohort(su)["basis"]["kind"] == "persona_role"
        su.execute("delete from private.lead where lead_id like 'CHP-%'")
        peers(su, 30, band="Another band", domain="Another domain")
        assert cohort(su)["basis"]["kind"] == "persona"
        su.execute("delete from private.lead where lead_id like 'CHP-%'")
        peers(su, 30, persona="P08")
        assert cohort(su)["basis"] == {"kind": "experience_role", "persona_code": None, "best_fit": False,
                                       "experience_band": BAND, "role_domain": DOMAIN_X, "leads": 30}
        # a provisional lead uses its suggested persona, marked best fit; peers must be counted in it
        su.execute("delete from private.lead where lead_id like 'CHP-%'")
        peers(su, 30)
        make_target(su, persona="PROV", suggested=PERSONA)
        basis = cohort(su)["basis"]
        assert basis["kind"] == "persona_experience_role" and basis["best_fit"] is True
        su.execute("update private.lead_persona set persona_code = 'PROV' where lead_id like 'CHP-%'")
        assert cohort(su)["basis"]["kind"] == "experience_role"
        # a lead without band and domain and without a persona gets no group
        make_target(su, persona="NCP", band=None, domain=None)
        assert cohort(su) is None


def test_chat_cohort_contains_no_ids_or_text(su):
    with su.transaction(force_rollback=True):
        make_target(su)
        su.execute("update private.lead_item set category = 'OBJ_C01' where item_id = %s", [f"{LEAD}-o1"])
        ids = peers(su, 40, objection="OBJ_C01", motivation="MOT_C01", exchange="OBJ_C01")
        group = cohort(su)
    text = json.dumps(group)
    assert group and group["leads"] == 40
    for lead_id in ids:
        assert lead_id not in text
    for piece in ("CC-", "EX-", "I-", "peer quote", "peer objection", "peer lead quote", "Peer reply",
                  "peer advisor turn", "2026-09", "T-"):
        assert piece not in text, piece


def test_chat_group_peer_replies_follow_the_flag(su, world):
    with su.transaction(force_rollback=True):
        make_target(su)
        su.execute("update private.lead_item set category = 'OBJ_C01' where item_id = %s", [f"{LEAD}-o1"])
        ids = peers(su, 30, objection="OBJ_C01", exchange="OBJ_C01")
        peers(su, 5, start=31, objection="OBJ_C01", exchange="OBJ_C01", outcome="pushback")
        with acting(su, world.users["pa_a1"]) as conn:
            out = conn.execute("select api.chat_ask(%s, %s, %s)", [LEAD, "What worked?", key()]).fetchone()[0]
        claim(su)
        rid = out["request_id"]
        on = worker(su, "select worker.chat_group(%s, %s, '{}')", [rid, WORKER])  # seeded on
        su.execute(*flag("chat_peer_replies", False))
        off = worker(su, "select worker.chat_group(%s, %s, '{}')", [rid, WORKER])
        su.execute(*flag("chat_peer_replies", "true"))  # only JSON true switches it on
        not_bool = worker(su, "select worker.chat_group(%s, %s, '{}')", [rid, WORKER])
        su.execute(*flag("chat_peer_replies", True))
        small = worker(su, "select worker.chat_group(%s, %s, '{\"min\": 20, \"cell\": 36}')", [rid, WORKER])
        none = worker(su, "select worker.chat_group(%s, %s, '{\"min\": 500}')", [rid, WORKER])
        lost = worker(su, "select worker.chat_group(%s, %s, '{}')", [rid, "someone-else"])
        for bad in ('{"min": 19}', '{"cell": 4}', '{"min": "30"}', '[1]'):
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                worker(su, "select worker.chat_group(%s, %s, %s::jsonb)", [rid, WORKER, bad])
    assert off is not None and "peer_replies" not in off and off["leads"] == 35
    assert "peer_replies" not in not_bool
    assert set(on) - set(off) == {"peer_replies"}
    replies = on["peer_replies"]
    # one per peer lead, two per theme, six in all; the theme this lead raised; advanced only
    assert len(replies) == 2
    assert all(set(r) == {"theme_code", "theme_label", "reply_summary"} for r in replies)
    assert {r["theme_code"] for r in replies} == {"OBJ_C01"}
    assert all(r["reply_summary"].startswith("Peer reply summary 0") for r in replies)
    assert all(int(r["reply_summary"][-3:]) <= 30 for r in replies)  # never a pushback reply
    text = json.dumps(replies)
    for lead_id in ids:
        assert lead_id not in text
    assert small is None  # every figure rests on fewer than 36 leads
    assert none is None and lost is None


def test_chat_peer_replies_need_a_theme_the_lead_raised(su):
    with su.transaction(force_rollback=True):
        make_target(su)
        su.execute("update private.lead_item set category = 'OBJ_C03' where item_id = %s", [f"{LEAD}-o1"])
        su.execute("delete from private.objection_exchange where lead_id = %s", [LEAD])
        peers(su, 30, objection="OBJ_C01", exchange="OBJ_C01")
        basis = cohort(su)["basis"]
        replies = su.execute("select private.chat_peer_replies(%s, %s, 10)", [LEAD, Jsonb(basis)]).fetchone()[0]
    assert replies == []


# ---------------------------------------------------------------------------
# Catalog, grants, erasure, the down file
# ---------------------------------------------------------------------------


def test_chat_tables_rls_on_no_policies_no_api_role_grants(su):
    for table in ("chat_request", "chat_usage", "chat_user_day"):
        rls, owner = su.execute(
            "select relrowsecurity, pg_get_userbyid(relowner) from pg_class where oid = %s::regclass",
            [f"private.{table}"]).fetchone()
        assert rls and owner == "hub_api"
        assert su.execute("select count(*) from pg_policies where schemaname = 'private' and tablename = %s",
                          [table]).fetchone()[0] == 0
        for role in API_ROLES + ("hub_worker",):
            for privilege in ("select", "insert", "update", "delete"):
                assert not su.execute("select has_table_privilege(%s, %s, %s)",
                                      [role, f"private.{table}", privilege]).fetchone()[0]
    assert su.execute("select has_table_privilege('hub_worker', 'worker.chat_usage', 'select')").fetchone()[0]
    for privilege in ("insert", "update", "delete"):
        assert not su.execute("select has_table_privilege('hub_worker', 'worker.chat_usage', %s)",
                              [privilege]).fetchone()[0]
    for role in API_ROLES:
        assert not su.execute("select has_table_privilege(%s, 'worker.chat_usage', 'select')", [role]).fetchone()[0]
    assert su.execute("select to_regclass('worker.chat_request')").fetchone()[0] is None


WORKER_CHAT = ["worker.chat_claim(text,integer,integer)", "worker.chat_set_question(bigint,text,text)",
               "worker.chat_context(bigint,text,jsonb)", "worker.chat_group(bigint,text,jsonb)",
               "worker.chat_heartbeat(bigint,text,integer,text,jsonb)",
               "worker.chat_finish(bigint,text,text,jsonb,text,jsonb)", "worker.chat_reclaim()",
               "worker.prune_chat(integer)"]


@pytest.mark.parametrize("signature", WORKER_CHAT)
def test_worker_chat_functions_hub_worker_only(su, signature):
    oid = su.execute("select %s::regprocedure::oid", [signature]).fetchone()[0]
    owner, secdef, config = su.execute(
        "select pg_get_userbyid(proowner), prosecdef, proconfig from pg_proc where oid = %s", [oid]).fetchone()
    assert owner == "hub_api" and secdef and config == ['search_path=""']
    for role in API_ROLES:
        assert not su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0]
    assert su.execute("select has_function_privilege('hub_worker', %s, 'execute')", [oid]).fetchone()[0]


def test_private_chat_functions_reach_no_role(su):
    rows = su.execute("""select p.oid, p.oid::regprocedure::text from pg_proc p
                         join pg_namespace n on n.oid = p.pronamespace
                         where n.nspname = 'private' and p.proname like 'chat\\_%%'""").fetchall()
    # 10 of 20261213002000; of 20261214002100, 10 transcript-store helpers and the group cache's clear trigger
    assert len(rows) == 21
    for oid, signature in rows:
        for role in API_ROLES + ("hub_worker",):
            assert not su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0], \
                (role, signature)


def test_admin_access_log_accepts_chat_actions(as_user, su):
    ask(as_user, "pa_a1")
    for action in ("chat_ask", "chat_answer", "chat_read", "chat_clear"):
        page = as_user("admin").call("admin_access_log", p_action=action)
        assert all(r["action"] == action for r in page["rows"])
    assert [r["lead_id"] for r in as_user("leader").call("admin_access_log", p_action="chat_ask")["rows"]] == [LEAD]
    expect_error("invalid_argument", as_user("admin").call, "admin_access_log", p_action="chat_cancel")


def test_chat_erasure_cascades(as_user, world, su):
    rid = ask(as_user, "pa_a1")["request_id"]
    insert_turn(su, world.users["mgr_a"].user_id, LEAD)
    with su.transaction(force_rollback=True):
        su.execute("delete from private.lead where lead_id = %s", [LEAD])
        assert su.execute("select count(*) from private.chat_request").fetchone()[0] == 0
        assert usage(su)["asked"] == 1  # the ledger holds no lead id and stays
    assert row(su, rid)["state"] == "queued"


def test_the_down_file_keeps_audit_rows_and_the_up_file_puts_everything_back(as_user, su):
    ask(as_user, "pa_a1")
    later = "20261214002100_chat_transcripts.sql"  # builds on this migration: down first, up last
    # 20261219002600 adds a rate action the restored check would refuse: down first, up last too
    exports = "20261219002600_exports.sql"
    # 20261225003200 adds two more rate actions and an access-log action: down before exports
    lead_load = "20261225003200_lead_load.sql"
    with su.transaction(force_rollback=True):
        su.execute((ROOT / "supabase" / "migrations_down" / lead_load).read_text(encoding="utf-8"))
        su.execute((ROOT / "supabase" / "migrations_down" / exports).read_text(encoding="utf-8"))
        su.execute((ROOT / "supabase" / "migrations_down" / later).read_text(encoding="utf-8"))
        su.execute(DOWN.read_text(encoding="utf-8"))
        assert su.execute("select to_regclass('private.chat_request')").fetchone()[0] is None
        assert su.execute("select count(*) from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
                          "where p.proname like 'chat\\_%%' or p.proname = 'prune_chat'").fetchone()[0] == 0
        # the audit rows of chat actions stay; the restored check is not validated against them
        assert su.execute("select count(*) from private.access_log where action = 'chat_ask'").fetchone()[0] == 1
        assert su.execute("select convalidated from pg_constraint where conname = 'access_log_action_check'"
                          ).fetchone()[0] is False
        assert su.execute("select count(*) from private.rate_limit where action like 'chat%%'").fetchone()[0] == 0
        assert su.execute("select count(*) from private.app_flag where name like 'chat%%'").fetchone()[0] == 0
        # the worker's status row goes too, so the Ops page shows no stale chat entry
        assert su.execute("select count(*) from private.sync_state where lane = 'analysis' and source = 'chat'"
                          ).fetchone()[0] == 0
        su.execute(UP.read_text(encoding="utf-8"))
        assert su.execute("select convalidated from pg_constraint where conname = 'access_log_action_check'"
                          ).fetchone()[0] is True
        assert su.execute("select count(*) from private.rate_limit where action like 'chat%%'").fetchone()[0] == 3
        assert su.execute("select value from private.app_flag where name = 'chat_peer_replies'").fetchone()[0] is True
        oid = su.execute("select 'api.chat_ask(text,text,uuid)'::regprocedure::oid").fetchone()[0]
        assert su.execute("select has_function_privilege('authenticated', %s, 'execute')", [oid]).fetchone()[0]
        assert not su.execute("select has_function_privilege('anon', %s, 'execute')", [oid]).fetchone()[0]
        su.execute((ROOT / "supabase" / "migrations" / later).read_text(encoding="utf-8"))
        su.execute((ROOT / "supabase" / "migrations" / exports).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Review fixes: grouped phone numbers, lost runs and the caps, the day cap across users, run size
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("vector", VECTORS["chat_vectors"], ids=lambda v: v["name"])
def test_chat_mask_basic_masks_grouped_phone_numbers(su, vector):
    assert su.execute("select private.chat_mask_basic(%s)", [vector["input"]]).fetchone()[0] == vector["expected"]


def test_chat_vectors_cover_the_grouped_forms():
    masked = {v["input"] for v in VECTORS["chat_vectors"] if "[PHONE]" in v["expected"]}
    for number in ("98765 43210", "+91 98765-43210", "9876 543 210", "98765.43210", "091-98765 43210"):
        assert any(number in text for text in masked), number
    for text in ("on 2026-12-09 14:30 they said", "paid 15,000 then 20,000", "call 3 on 12 Nov", "batch 12 34",
                 "in 2 to 3 weeks"):
        assert {"input": text, "expected": text} in [{k: v[k] for k in ("input", "expected")}
                                                    for v in VECTORS["chat_vectors"]], text


def test_chat_ask_stores_a_grouped_phone_number_masked(as_user, su):
    out = ask(as_user, "pa_a1", question="He gave us 98765 43210 and +91 98765-43210, what next?")
    assert row(su, out["request_id"])["question"] == "He gave us [PHONE] and [PHONE], what next?"


def lost_run(su, as_user, user: str, lead: str, progress: str | None) -> int:
    """A question asked at the fixture clock, claimed, moved to `progress`, whose lease then passed."""
    rid = ask(as_user, user, lead)["request_id"]
    assert claim(su, worker_id=f"w-{user}")["request_id"] == rid
    su.execute("update private.chat_request set asked_at = '2026-12-02T11:55:00+05:30' where request_id = %s", [rid])
    if progress:
        worker(su, "select worker.chat_heartbeat(%s, %s, 60, %s)", [rid, f"w-{user}", progress])
    su.execute("update private.chat_request set lease_until = now() - interval '1 second' where request_id = %s",
               [rid])
    return rid


@pytest.mark.parametrize("progress,counted", [("asking", True), ("checking", True), ("reading", False), (None, False)])
def test_chat_reclaim_counts_a_lost_run_that_may_have_called_the_model(as_user, world, su, progress, counted):
    rid = lost_run(su, as_user, "pa_a1", LEAD, progress)
    out = worker(su, "select worker.chat_reclaim()")
    assert out == {"failed": 1, "expired": 0, "ran": 1 if counted else 0}
    r = row(su, rid)
    assert (r["state"], r["fail_reason"], r["question"]) == ("failed", "worker_lost", "[withheld]")
    mine = su.execute(
        "select coalesce(sum(ran), 0) from private.chat_user_day where user_id = %s and day = '2026-12-02'",
        [world.users["pa_a1"].user_id]).fetchone()[0]
    day = su.execute("select coalesce(sum(ran), 0) from private.chat_usage where day = '2026-12-02'").fetchone()[0]
    assert (mine, day) == ((1, 1) if counted else (0, 0))


def test_chat_lost_runs_count_against_the_caps(as_user, world, su):
    su.execute(*status_row(user_day_max=1, day_max=2))
    lost_run(su, as_user, "pa_a1", LEAD, "asking")
    worker(su, "select worker.chat_reclaim()")
    s = as_user("pa_a1").call("chat_open", p_lead_id=LEAD)["status"]
    assert s["reason"] == "user_day_cap" and s["user_left_today"] == 0
    assert ask(as_user, "pa_a1")["state"] == "refused"
    lost_run(su, as_user, "pa_a2", OTHER, "checking")
    worker(su, "select worker.chat_reclaim()")
    assert as_user("mgr_a").call("chat_open", p_lead_id=LEAD)["status"]["reason"] == "day_cap"
    # a lost run that never reached the model does not use up anyone's day
    su.execute("delete from private.chat_user_day")
    su.execute("delete from private.chat_usage")
    lost_run(su, as_user, "pa_a1", LEAD2, "reading")
    worker(su, "select worker.chat_reclaim()")
    assert as_user("pa_a1").call("chat_open", p_lead_id=LEAD)["status"]["available"] is True


def test_chat_reclaim_counts_ran_on_the_day_it_was_asked(as_user, world, su):
    lost_run(su, as_user, "pa_a1", LEAD, "asking")
    su.execute("update private.chat_request set asked_at = '2026-12-01T21:50:00+05:30'")
    worker(su, "select worker.chat_reclaim()")
    assert su.execute("select day::text, ran from private.chat_usage where ran > 0").fetchall() == [("2026-12-01", 1)]
    assert su.execute("select day::text, ran from private.chat_user_day where ran > 0").fetchall() == [
        ("2026-12-01", 1)]


def test_chat_day_cap_holds_for_asks_at_the_same_moment(db_url, world, su):
    """Two people asking at once cannot both take the day's last answer: the second ask waits for
    the first to commit, then sees it."""
    su.execute(*status_row(day_max=1))
    results: dict[str, object] = {}
    with psycopg.connect(db_url, autocommit=True) as c1, psycopg.connect(db_url, autocommit=True) as c2:
        with c1.transaction():
            with acting(c1, world.users["pa_a1"]) as conn:
                results["first"] = conn.execute("select api.chat_ask(%s, %s, %s)",
                                                [LEAD, "First person's question", key()]).fetchone()[0]

            def second():
                results["second"] = Api(c2, world.users["pa_a2"]).call(
                    "chat_ask", p_lead_id=OTHER, p_question="Second person's question", p_client_key=key())

            thread = threading.Thread(target=second)
            thread.start()
            thread.join(1.0)
            assert thread.is_alive(), "the second ask should wait for the first to commit"
        thread.join(10)
    assert results["first"]["state"] == "queued"
    assert results["second"]["state"] == "refused" and results["second"]["status"]["reason"] == "day_cap"
    assert su.execute("select count(*) from private.chat_request").fetchone()[0] == 1


def test_chat_finish_run_limit_is_bytes_of_the_stored_jsonb(as_user, su):
    rid = ask(as_user, "pa_a1")["request_id"]
    claim(su)
    big = {f"k{n:03d}": n for n in range(80)}  # under 1024 characters of JSON, over 1024 bytes as jsonb
    assert len(json.dumps(big)) < 1024
    assert su.execute("select pg_column_size(%s::jsonb)", [json.dumps(big)]).fetchone()[0] > 1024
    with pytest.raises(psycopg.errors.InvalidParameterValue) as info:
        finish(su, rid, run=big)
    assert info.value.diag.message_detail == "p_run"
    small = {f"k{n:03d}": n for n in range(30)}
    assert su.execute("select pg_column_size(%s::jsonb)", [json.dumps(small)]).fetchone()[0] <= 1024
    assert finish(su, rid, run=small) is True
