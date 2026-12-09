"""Chat transcripts (migration 20261214002100_chat_transcripts): the store of masked call
transcripts per lead, its worker functions, the flag and its clamps, the cap and the database stop
line, retention, the group figures' cache, and above all isolation: stored text of one lead must
never reach a question about another lead, a worker that lost the request, or an asker who lost
access, and a lead is fetched from the source at most once a day. Every transcript line here is
invented; masking vectors come from worker/tests/fixtures/mask_vectors.json (tx_vectors)."""

from __future__ import annotations

import json
import random
import string
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

from helpers import CLOCK, IST, ROOT, ApiError

MIGRATION = "20261214002100_chat_transcripts.sql"
UP = ROOT / "supabase" / "migrations" / MIGRATION
DOWN = ROOT / "supabase" / "migrations_down" / MIGRATION
VECTORS = json.loads((ROOT / "worker" / "tests" / "fixtures" / "mask_vectors.json").read_text(encoding="utf-8"))
API_ROLES = ("anon", "authenticated", "service_role")

LEAD = "T-A1-001"  # pa_a1's lead (manager mgr_a)
LEAD2 = "T-A1-002"  # pa_a1's second lead
OTHER = "T-A2-001"  # pa_a2's lead, same manager
FOREIGN = "T-B1-001"  # pa_b1's lead (another team)
WORKER = "chat-worker-1"
MASKER = "m1"
FLAG_SQL = """insert into private.app_flag (name, value) values (%s, %s)
              on conflict (name) do update set value = excluded.value"""
STATE_SQL = """insert into private.sync_state (lane, source, detail) values ('analysis', 'chat', %s)
               on conflict (lane, source) do update set detail = excluded.detail"""
ON = {"use": True, "handoff": True, "fill": True, "cap_mb": 12, "db_stop_mb": 455, "recent_days": 10,
      "unasked_days": 10, "keep_days": 30, "lead_max_kb": 300, "user_fills_day": 10}
TX_TABLES = ("chat_tx_lead", "chat_tx_call", "chat_tx_miss", "chat_group_cache")
WORKER_TX = ["worker.chat_tx_plan(bigint,text,jsonb)", "worker.chat_tx_put(bigint,text,uuid,jsonb)",
             "worker.chat_tx_fill_done(bigint,text,uuid,jsonb)", "worker.chat_transcript(bigint,text,jsonb)",
             "worker.chat_tx_handoff_want(jsonb)", "worker.chat_tx_handoff_put(jsonb)", "worker.prune_chat_tx(text)",
             "worker.chat_tx_stats()"]


def flag(name: str, value):
    return FLAG_SQL, [name, Jsonb(value)]


def tx_flag(**over):
    return flag("chat_transcripts", {**ON, **over})


def status_detail(**over) -> dict:
    detail = {"on": True, "open": True, "reason": None, "until": None, "work_start": "08:00",
              "work_stop": "22:00", "last_claim_at": "21:57", "day_max": 100, "user_day_max": 20,
              "queue_max": 20, "keep_days": 30, "beat_at": "2026-12-02T11:59:30+05:30"}
    detail.update(over)
    return detail


def clean(conn: psycopg.Connection) -> None:
    conn.execute("delete from private.chat_request")
    conn.execute("delete from private.chat_usage")
    conn.execute("delete from private.chat_user_day")
    for table in TX_TABLES:
        conn.execute(f"delete from private.{table}")
    conn.execute("delete from private.access_log where action like 'chat%%'")
    conn.execute("update private.call set transcript_id = null"
                 " where call_id like 'C-T-%%' and transcript_id is not null")
    conn.execute(*flag("chat_roles", ["pa", "manager", "leadership", "admin"]))
    conn.execute(*flag("chat_peer_replies", True))
    conn.execute(*flag("clock_override", CLOCK))
    conn.execute(*flag("maintenance", False))
    conn.execute(*flag("chat_transcripts", {**ON, "use": False, "handoff": False, "fill": False}))
    conn.execute("delete from private.app_flag where name = 'codex_paused_until'")
    conn.execute(STATE_SQL, [Jsonb(status_detail())])


@pytest.fixture(autouse=True)
def tx(su):
    """Chat open, the flag as deployed (all parts off), no stored transcripts; cleaned after too."""
    clean(su)
    yield su
    clean(su)
    su.execute("delete from private.sync_state where lane = 'analysis' and source = 'chat'")


def key() -> uuid.UUID:
    return uuid.uuid4()


def worker(conn: psycopg.Connection, statement: str, params=None):
    """Run one statement as hub_worker (in its own transaction, or a savepoint inside one)."""
    with conn.transaction():
        conn.execute("set local role hub_worker")
        value = conn.execute(statement, params or []).fetchone()[0]
        conn.execute("reset role")
    return value


@contextmanager
def acting(conn: psycopg.Connection, user):
    claims = {"sub": str(user.user_id), "role": "authenticated", "aud": "authenticated", "email": user.email}
    with conn.transaction():
        conn.execute("select set_config('request.jwt.claims', %s, true)", [json.dumps(claims)])
        conn.execute("set local role authenticated")
        yield conn
        conn.execute("reset role")


def asked(su, world, user: str = "pa_a1", lead: str = LEAD, question: str = "What did they say about the fee?",
          worker_id: str = WORKER) -> int:
    """Inside an open transaction: the user asks about the lead and the worker claims it."""
    with acting(su, world.users[user]) as conn:
        out = conn.execute("select api.chat_ask(%s, %s, %s)", [lead, question, key()]).fetchone()[0]
    assert out["state"] == "queued", out
    got = worker(su, "select worker.chat_claim(%s, 180, 180)", [worker_id])
    assert got["request_id"] == out["request_id"]
    return out["request_id"]


def plan(conn, rid: int, worker_id: str = WORKER, **opts):
    return worker(conn, "select worker.chat_tx_plan(%s, %s, %s)", [rid, worker_id, Jsonb({"masker": MASKER, **opts})])


def put(conn, rid: int, token, calls: list[dict], worker_id: str = WORKER):
    return worker(conn, "select worker.chat_tx_put(%s, %s, %s, %s)", [rid, worker_id, token, Jsonb(calls)])


def fill_done(conn, rid: int, token, result: dict | None = None, worker_id: str = WORKER):
    return worker(conn, "select worker.chat_tx_fill_done(%s, %s, %s, %s)",
                  [rid, worker_id, token, None if result is None else Jsonb(result)])


def transcript(conn, rid: int, worker_id: str = WORKER, **opts):
    return worker(conn, "select worker.chat_transcript(%s, %s, %s)", [rid, worker_id, Jsonb(opts)])


def finish(conn, rid: int, worker_id: str = WORKER) -> bool:
    return worker(conn, "select worker.chat_finish(%s, %s, 'done', %s, null, null)",
                  [rid, worker_id, Jsonb({"text": "An invented answer.", "citations": []})])


def with_transcripts(conn, lead: str, calls=(1, 2), prefix: str = "TX") -> list[str]:
    """Give calls of the lead a transcript id; returns their call ids."""
    ids = [f"C-{lead}-{n}" for n in calls]
    for call_id in ids:
        conn.execute("update private.call set transcript_id = %s where call_id = %s", [f"{prefix}-{call_id}", call_id])
    return ids


def compact(call_id: str, lines: list[str], transcript_id: str | None = None, masker: str = MASKER, **extra) -> dict:
    """A compact call: one passage per line."""
    body = "\n".join(lines)
    starts, pos = [], 0
    for line in lines:
        starts.append(pos)
        pos += len(line) + 1
    return {"call_id": call_id, "transcript_id": transcript_id or f"TX-{call_id}", "body": body, "starts": starts,
            "at_s": [i * 30 for i in range(len(lines))], "turns": len(lines), "masker": masker, **extra}


def story(call_id: str, tag: str, transcript_id: str | None = None) -> dict:
    return compact(call_id, [f"L invented line one {tag} about the weekday batch",
                             f"A invented reply {tag} about the fee plan",
                             f"L invented closing {tag} we talk next week"], transcript_id)


def store(conn, lead: str, call: dict, source: str = "analysis") -> dict:
    """Store one call directly through the shared helper (setup only; superuser)."""
    return conn.execute("select private.chat_tx_store_call(%s, %s, %s)", [lead, Jsonb(call), source]).fetchone()[0]


def noise(n: int, seed: str) -> str:
    rnd = random.Random(seed)
    return "".join(rnd.choice(string.ascii_lowercase + " ") for _ in range(n))


def big(call_id: str, n: int = 2500) -> dict:
    return compact(call_id, ["L " + noise(n, call_id)])


def usage(conn) -> dict:
    cur = conn.execute("select * from private.chat_usage where day = '2026-12-02'")
    values = cur.fetchone()
    return dict(zip([d.name for d in cur.description], values, strict=True)) if values else {}


def claimed(su, world, user="pa_a1", lead=LEAD, **flag_over):
    """Inside an open transaction: transcripts on, a question claimed and its fill claimed."""
    su.execute(*tx_flag(**flag_over))
    with_transcripts(su, lead)
    rid = asked(su, world, user, lead)
    p = plan(su, rid)
    assert p["fill"] == "claimed", p
    return rid, p["fill_token"]


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------

MARKS = {LEAD: "Alphamark", OTHER: "Bravomark", FOREIGN: "Charliemark", LEAD2: "Deltamark"}


@pytest.mark.parametrize("user", ["pa_a1", "mgr_a", "leader"])
def test_chat_transcript_holds_only_the_request_lead(su, world, user):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        for lead, tag in MARKS.items():
            for call_id in with_transcripts(su, lead):
                assert store(su, lead, story(call_id, tag))["result"] == "stored"
        # the question names the other leads' words: search must still stay inside this lead
        rid = asked(su, world, user, LEAD, "What did Bravomark Charliemark Deltamark say about the fee?")
        p = plan(su, rid)
        out = transcript(su, rid, max_chars=200000)
    text = json.dumps(out) + json.dumps(p)
    assert "Alphamark" in text and len(out["passages"]) == 6
    for tag in ("Bravomark", "Charliemark", "Deltamark"):
        assert tag not in text, tag
    for lead in (OTHER, FOREIGN, LEAD2):
        assert lead not in text, lead
    assert f'"{LEAD}"' not in text  # never the lead id itself
    assert {x["call_id"] for x in out["passages"]} == {f"C-{LEAD}-1", f"C-{LEAD}-2"}
    assert set(p) == {"conf", "calls_total", "stored", "missing", "skipped", "fill"}  # nothing to fill
    assert p["fill"] == "none" and p["stored"] == 2 and p["calls_total"] == 2


def test_chat_transcript_excludes_moved_and_superseded_calls(su, world):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        one, two = with_transcripts(su, LEAD)
        store(su, LEAD, story(one, "Alphamark"))
        store(su, LEAD, story(two, "Alphamark"))
        # call 1 now points at a newer transcript; call 2 moved to another lead
        su.execute("update private.call set transcript_id = 'TX-newer' where call_id = %s", [one])
        su.execute("update private.call set lead_id = %s where call_id = %s", [OTHER, two])
        rid = asked(su, world, "pa_a1", LEAD)
        mine = transcript(su, rid, max_chars=200000)
        p = plan(su, rid)
        finish(su, rid)
        rid2 = asked(su, world, "pa_a2", OTHER)
        theirs = transcript(su, rid2, max_chars=200000)
    assert mine["passages"] == [] and theirs["passages"] == []
    assert next(c for c in mine["calls"] if c["call_id"] == one)["missing_reason"] == "not_loaded"
    assert [m["call_id"] for m in p["missing"]] == [one]  # the newer transcript counts as missing
    assert all(c["call_id"] != two for c in mine["calls"])
    assert next(c for c in theirs["calls"] if c["call_id"] == two)["stored"] is False


@pytest.mark.parametrize("fn", ["plan", "transcript"])
@pytest.mark.parametrize("change,reason", [
    ("reassigned", "scope_lost"), ("disabled", "scope_lost"), ("removed", "scope_lost"), ("role_off", "role"),
])
def test_chat_tx_plan_and_read_recheck_scope(su, world, fn, change, reason):
    a1 = world.users["pa_a1"]
    changes = {
        "reassigned": ("update private.lead set owner_person_id = %s, manager_person_id = %s where lead_id = %s",
                       [world.person_ids["pa_b1"], world.person_ids["mgr_b"], LEAD]),
        "disabled": ("update private.app_user set disabled_by_admin = true, disabled_at = now() where user_id = %s",
                     [a1.user_id]),
        "removed": ("update private.lead set removed_at = now() where lead_id = %s", [LEAD]),
        "role_off": flag("chat_roles", ["manager", "leadership", "admin"]),
    }
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        for call_id in with_transcripts(su, LEAD):
            store(su, LEAD, story(call_id, "Alphamark"))
        rid = asked(su, world, "pa_a1", LEAD)
        assert transcript(su, rid)["passages"]  # readable before the change
        su.execute(*changes[change])
        got = plan(su, rid) if fn == "plan" else transcript(su, rid)
        r = su.execute("select state, fail_reason from private.chat_request where request_id = %s", [rid]).fetchone()
        logged = su.execute("select filters from private.access_log where action = 'chat_answer'").fetchall()
        after = (transcript(su, rid), plan(su, rid))
        lead_row = su.execute("select last_used_at from private.chat_tx_lead where lead_id = %s", [LEAD]).fetchone()
    assert got == {"refused": reason}
    assert r == ("refused", reason)
    assert [f[0]["fail_reason"] for f in logged] == [reason]
    assert after == (None, None)  # the request is no longer running: nothing more is returned
    assert lead_row == (None,)  # a refused plan never marks the lead as asked about


def test_chat_tx_functions_are_fenced_on_worker_and_lease(su, world):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        for call_id in with_transcripts(su, LEAD):
            store(su, LEAD, story(call_id, "Alphamark"))
        rid = asked(su, world)
        other = (transcript(su, rid, "someone-else"), plan(su, rid, "someone-else"))
        su.execute("update private.chat_request set lease_until = now() - interval '1 second' where request_id = %s",
                   [rid])
        lapsed = (transcript(su, rid), plan(su, rid))
        state = su.execute("select state from private.chat_request where request_id = %s", [rid]).fetchone()[0]
    assert other == (None, None) and lapsed == (None, None)
    assert state == "running"  # a lost fence changes nothing


def test_chat_tx_put_refuses_calls_of_another_lead_and_wrong_transcript(su, world):
    with su.transaction(force_rollback=True):
        with_transcripts(su, OTHER)
        rid, token = claimed(su, world)
        out = put(su, rid, token, [story(f"C-{OTHER}-1", "Bravomark"),  # another lead's call, its own transcript id
                                   story(f"C-{LEAD}-1", "Alphamark", transcript_id="TX-not-this-one"),
                                   story("C-NO-SUCH-CALL", "Alphamark"),
                                   {"call_id": f"C-{LEAD}-2", "body": 5}])
        rows = su.execute("select call_id from private.chat_tx_call").fetchall()
    assert out == {"stored": 0, "refused": {"other_lead": 1, "transcript_changed": 1, "no_call": 1, "invalid": 1},
                   "over_cap": False, "db_full": False, "evicted": 0}
    assert rows == []


def test_chat_tx_put_needs_a_live_token_and_the_request_fence(su, world):
    with su.transaction(force_rollback=True):
        rid, token = claimed(su, world)
        call = story(f"C-{LEAD}-1", "Alphamark")
        wrong = put(su, rid, str(uuid.uuid4()), [call])
        other_worker = put(su, rid, token, [call], worker_id="someone-else")
        su.execute("update private.chat_tx_lead set fill_until = now() - interval '1 second' where lead_id = %s",
                   [LEAD])
        expired = put(su, rid, token, [call])
        expired_done = fill_done(su, rid, token)  # the lease ran out: the token still releases it
        su.execute("update private.chat_tx_lead set fill_worker = %s, fill_token = %s,"
                   " fill_until = now() + interval '5 minutes' where lead_id = %s", [WORKER, token, LEAD])
        live = put(su, rid, token, [call])
        assert fill_done(su, rid, token) is True
        released = put(su, rid, token, [story(f"C-{LEAD}-2", "Alphamark")])
        twice = fill_done(su, rid, token)
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            put(su, rid, token, [call] * 11)
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            put(su, rid, None, [call])
        stored = [r[0] for r in su.execute("select call_id from private.chat_tx_call").fetchall()]
    assert wrong is None and other_worker is None and expired is None
    assert expired_done is True
    assert live["stored"] == 1 and released is None and twice is False
    assert stored == [f"C-{LEAD}-1"]


def test_chat_tx_put_refuses_unmasked_bodies_and_accepts_masked_vectors(su, world):
    vectors = VECTORS["tx_vectors"]
    unmasked = [v for v in vectors if v["input"] != v["expected"]]
    names = {v["name"] for v in unmasked}
    for needed in ("email", "phone_grouped_space", "card", "aadhaar", "pan", "upi_known", "spoken_email"):
        assert needed in names, needed
    with su.transaction(force_rollback=True):
        rid, token = claimed(su, world)
        call_id = f"C-{LEAD}-1"
        for v in vectors:
            assert su.execute("select private.chat_mask_basic(%s)", [v["input"]]).fetchone()[0] == v["expected"], \
                v["name"]
            assert su.execute("select private.chat_mask_basic(%s)", [v["expected"]]).fetchone()[0] == v["expected"]
            if v in unmasked:
                out = put(su, rid, token, [compact(call_id, v["input"].split("\n"))])
                assert out["stored"] == 0 and out["refused"] == {"sql_refused": 1}, v["name"]
                miss = su.execute("select reason, retry_after = 'infinity' from private.chat_tx_miss"
                                  " where call_id = %s", [call_id]).fetchone()
                assert miss == ("sql_refused", True), v["name"]
            out = put(su, rid, token, [compact(call_id, v["expected"].split("\n"))])
            assert out["stored"] == 1, v["name"]
            assert su.execute("select body from private.chat_tx_call where call_id = %s",
                              [call_id]).fetchone()[0] == v["expected"]
            assert su.execute("select count(*) from private.chat_tx_miss").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["removed", "suppressed"])
def test_chat_tx_puts_refuse_removed_and_suppressed_leads(su, world, change):
    sql = {"removed": "update private.lead set removed_at = now() where lead_id = %s",
           "suppressed": "insert into private.erasure_suppression (lead_id, requested_by) values (%s, 'fixture')"}
    with su.transaction(force_rollback=True):
        rid, token = claimed(su, world)
        su.execute(sql[change], [LEAD])
        by_fill = put(su, rid, token, [story(f"C-{LEAD}-1", "Alphamark")])
        by_handoff = worker(su, "select worker.chat_tx_handoff_put(%s)", [Jsonb([story(f"C-{LEAD}-2", "Alphamark")])])
        want = worker(su, "select worker.chat_tx_handoff_want(%s)",
                      [Jsonb([{"call_id": f"C-{LEAD}-2", "transcript_id": f"TX-C-{LEAD}-2", "masker": MASKER}])])
        rows = su.execute("select count(*) from private.chat_tx_call").fetchone()[0]
    assert by_fill["refused"] == {"lead_removed": 1} and by_handoff["refused"] == {"lead_removed": 1}
    assert want == {"want": []} and rows == 0


def test_chat_tx_bytes_are_computed_in_sql(su, world):
    with su.transaction(force_rollback=True):
        rid, token = claimed(su, world)
        out = put(su, rid, token, [big(f"C-{LEAD}-1", 3000) | {"bytes": 1, "lead_id": OTHER},
                                   story(f"C-{LEAD}-2", "Alphamark") | {"bytes": 999999}])
        rows = su.execute(
            """select call_id, lead_id, bytes,
                      pg_column_size(body) + pg_column_size(starts) + pg_column_size(at_s) + 300
                 from private.chat_tx_call order by call_id""").fetchall()
        lead_row = su.execute("select calls_stored, bytes from private.chat_tx_lead where lead_id = %s",
                              [LEAD]).fetchone()
    assert out["stored"] == 2
    for call_id, lead_id, counted, expected in rows:
        assert lead_id == LEAD and counted == expected and 300 < counted < 5000, call_id
    assert lead_row == (2, sum(r[2] for r in rows))

# ---------------------------------------------------------------------------
# Never fetched twice: the plan, the lease, the day, the back-off, the per-person cap
# ---------------------------------------------------------------------------


def at(days: float = 0, minutes: float = 0) -> str:
    """A time relative to the fixture clock, as SQL text."""
    return f"(timestamptz '{CLOCK}' + interval '{days} days' + interval '{minutes} minutes')"


def test_chat_tx_plan_claims_once_per_lead_per_day(su, world):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        one, two = with_transcripts(su, LEAD)
        su.execute("""insert into private.transcript_seen (call_id, transcript_id, state, source_call_at)
                      values (%s, %s, 'job_created', '2026-11-03T10:05:00+05:30')""", [one, f"TX-{one}"])
        rid = asked(su, world)
        first = plan(su, rid)
        put(su, rid, first["fill_token"], [story(one, "Alphamark")])
        assert fill_done(su, rid, first["fill_token"], {"failed": True}) is True
        lead_row = su.execute("select fetched_on::text, fill_token, next_fill_after = " + at(minutes=30)
                              + " from private.chat_tx_lead where lead_id = %s", [LEAD]).fetchone()
        finish(su, rid)
        # the same day, another person, the same lead: never fetched again, whatever the first outcome
        rid2 = asked(su, world, "mgr_a")
        second = plan(su, rid2)
        # the next IST day while the back-off holds, then after it
        su.execute("update private.chat_tx_lead set fetched_on = date '2026-12-01',"
                   " next_fill_after = " + at(minutes=10) + " where lead_id = %s", [LEAD])
        later = plan(su, rid2)
        su.execute("update private.chat_tx_lead set next_fill_after = " + at(minutes=-1) + " where lead_id = %s",
                   [LEAD])
        third = plan(su, rid2)
        fills = su.execute("select user_id, fills from private.chat_user_day where fills > 0 order by fills").fetchall()
        u = usage(su)
    assert first["fill"] == "claimed" and first["lead_key"] == LEAD and first["conf"] == {"use": True, "fill": True}
    assert uuid.UUID(first["fill_token"])
    assert [m["call_id"] for m in first["missing"]] == [two, one]  # newest first
    seen = next(m for m in first["missing"] if m["call_id"] == one)
    assert seen["approx"] is False
    assert datetime.fromisoformat(seen["source_call_at"]) == datetime(2026, 11, 3, 10, 5, tzinfo=IST)
    assert next(m for m in first["missing"] if m["call_id"] == two)["approx"] is True  # the call's own start
    assert set(seen) == {"call_id", "transcript_id", "call_no", "started_at", "source_call_at", "approx"}
    assert lead_row == ("2026-12-02", None, True)
    assert second["fill"] == "today" and "fill_token" not in second and "lead_key" not in second
    assert second["stored"] == 1 and [m["call_id"] for m in second["missing"]] == [two]  # a stored call never
    assert later["fill"] == "later" and third["fill"] == "claimed"
    assert sorted(f[1] for f in fills) == [1, 1]  # pa_a1 and mgr_a each started one fill
    assert (u["tx_fills"], u["tx_fill_failed"]) == (1, 1)


def test_chat_tx_plan_decisions_and_arguments(su, world):
    with su.transaction(force_rollback=True):
        one, two = with_transcripts(su, LEAD)
        rid = asked(su, world)
        deployed = plan(su, rid)  # the flag as deployed: nothing written
        rows_off = su.execute("select count(*) from private.chat_tx_lead").fetchone()[0]
        su.execute(*tx_flag(fill=False))
        no_fill = plan(su, rid)
        used = su.execute("select last_used_at = " + at() + " from private.chat_tx_lead where lead_id = %s",
                          [LEAD]).fetchone()
        su.execute(*tx_flag(cap_mb=0))
        no_room = plan(su, rid)
        su.execute(*tx_flag(user_fills_day=0))
        no_fills = plan(su, rid)
        su.execute(*tx_flag())
        capped = plan(su, rid, fill_max_calls=1)
        for bad in ({"masker": "M1"}, {"masker": 1}, {}, {"masker": MASKER, "fill_max_calls": 0},
                    {"masker": MASKER, "fill_max_calls": 101}, {"masker": MASKER, "fill_max_calls": "2"}):
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                worker(su, "select worker.chat_tx_plan(%s, %s, %s)", [rid, WORKER, Jsonb(bad)])
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select worker.chat_tx_plan(%s, %s, '[]')", [rid, WORKER])
    assert deployed["fill"] == "off" and deployed["conf"] == {"use": False, "fill": False} and rows_off == 0
    assert deployed["calls_total"] == 2 and len(deployed["missing"]) == 2
    assert no_fill["fill"] == "off" and used == (True,)
    assert no_room["fill"] == "db_full" and no_fills["fill"] == "user_cap"
    assert capped["fill"] == "claimed" and [m["call_id"] for m in capped["missing"]] == [two]
    assert capped["skipped"] == {"over_fill_cap": 1}


def test_chat_tx_plan_concurrent_claims(db_url, world, su, as_user):
    su.execute(*tx_flag())
    with_transcripts(su, LEAD)
    r1 = as_user("pa_a1").call("chat_ask", p_lead_id=LEAD, p_question="First person's question?",
                               p_client_key=key())["request_id"]
    r2 = as_user("mgr_a").call("chat_ask", p_lead_id=LEAD, p_question="Second person's question?",
                               p_client_key=key())["request_id"]
    assert worker(su, "select worker.chat_claim('w1', 180, 180)")["request_id"] == r1
    assert worker(su, "select worker.chat_claim('w2', 180, 180)")["request_id"] == r2
    results: dict[str, object] = {}
    with psycopg.connect(db_url, autocommit=True) as c1, psycopg.connect(db_url, autocommit=True) as c2:
        with c1.transaction():
            results["first"] = plan(c1, r1, "w1")

            def second():
                results["second"] = plan(c2, r2, "w2")

            thread = threading.Thread(target=second)
            thread.start()
            thread.join(1.0)
            assert thread.is_alive(), "the second plan should wait for the first to commit"
        thread.join(10)
    assert results["first"]["fill"] == "claimed"
    assert results["second"]["fill"] == "busy" and "fill_token" not in results["second"]
    # the lease runs out: still not fetched again the same IST day
    su.execute("update private.chat_tx_lead set fill_until = now() - interval '1 second' where lead_id = %s", [LEAD])
    assert plan(su, r2, "w2")["fill"] == "today"
    # the next IST day the expired lease no longer holds anyone back
    su.execute(*flag("clock_override", "2026-12-03T12:00:00+05:30"))
    again = plan(su, r2, "w2")
    assert again["fill"] == "claimed" and again["fill_token"] != results["first"]["fill_token"]
    assert su.execute("select count(*) from private.chat_user_day where fills > 0").fetchone()[0] == 2


def test_chat_tx_user_fills_cap(su, world):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag(user_fills_day=1))
        with_transcripts(su, LEAD)
        with_transcripts(su, LEAD2)
        rid = asked(su, world, "pa_a1", LEAD)
        first = plan(su, rid)
        finish(su, rid)
        rid2 = asked(su, world, "pa_a1", LEAD2)
        capped = plan(su, rid2)
        finish(su, rid2)
        rid3 = asked(su, world, "mgr_a", LEAD2)  # another person may still start one
        other = plan(su, rid3)
    assert first["fill"] == "claimed" and capped["fill"] == "user_cap" and other["fill"] == "claimed"


def test_chat_tx_fill_done_records_misses_and_releases_the_lease(su, world):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        one, two, three, four, five = with_transcripts(su, LEAD, (1, 2, 3, 4, 5))
        (theirs,) = with_transcripts(su, OTHER, (1,))
        rid = asked(su, world)
        token = plan(su, rid, fill_max_calls=5)["fill_token"]
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            fill_done(su, rid, token, [1])  # type: ignore[arg-type]
        assert fill_done(su, rid, str(uuid.uuid4()), {}) is False
        assert fill_done(su, rid, token, {}, worker_id="someone-else") is False
        done = fill_done(su, rid, token, {
            "failed": False, "bq_bytes": 123456,
            "misses": [{"call_id": one, "transcript_id": f"TX-{one}", "reason": "not_found"},
                       {"call_id": theirs, "transcript_id": f"TX-{theirs}", "reason": "not_found"},  # another lead
                       {"call_id": two, "transcript_id": "TX-not-current", "reason": "not_found"},  # old transcript
                       {"call_id": two, "reason": "made_up"}],
            "masking_refused": [three], "over_query_cap": [{"call_id": four}],
            "over_fill_cap": [{"call_id": five, "transcript_id": f"TX-{five}"}], "bogus": [two]})
        misses = su.execute(
            "select call_id, reason, case when retry_after = 'infinity' then 'never'"
            " when retry_after = " + at(days=7) + " then '7d' when retry_after = " + at(days=1) + " then '1d' end"
            " from private.chat_tx_miss order by call_id").fetchall()
        lead_row = su.execute("select fill_worker, fill_token, fill_until, next_fill_after, fetched_on::text"
                              " from private.chat_tx_lead where lead_id = %s", [LEAD]).fetchone()
        u = usage(su)
        finish(su, rid)
        rid2 = asked(su, world, "mgr_a")
        after = plan(su, rid2)
    assert done is True
    assert misses == [(one, "not_found", "7d"), (three, "masking_refused", "never"), (four, "over_query_cap", "1d"),
                      (five, "over_fill_cap", "1d")]
    assert lead_row == (None, None, None, None, "2026-12-02")
    assert (u["tx_fills"], u["tx_fill_failed"], u["tx_bq_bytes"]) == (1, 0, 123456)
    assert after["skipped"] == {"not_found": 1, "masking_refused": 1, "over_query_cap": 1, "over_fill_cap": 1}
    assert [m["call_id"] for m in after["missing"]] == [two] and after["fill"] == "today"


# ---------------------------------------------------------------------------
# The cap, eviction, the per-lead cap, the database stop line, the flag
# ---------------------------------------------------------------------------


def test_chat_tx_cap_evicts_unasked_then_least_recent(su, world):
    w, u_old, u_new, k_old, k_new = "T-A1-001", "T-A1-002", "T-A1-003", "T-A1-004", "T-A1-005"
    r, f = "T-A2-001", "T-A2-002"
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag(cap_mb=1))
        for lead in (u_old, u_new, k_old, k_new, r, f):
            (call_id,) = with_transcripts(su, lead, (1,))
            assert store(su, lead, big(call_id))["result"] == "stored"
        size = su.execute("select min(bytes), max(bytes) from private.chat_tx_call").fetchone()
        assert size[0] == size[1]
        s = size[0]
        for lead, when in ((k_old, at(days=-5)), (k_new, at(days=-2)), (r, at(minutes=-5)), (f, at(days=-6))):
            su.execute(f"update private.chat_tx_lead set last_used_at = {when} where lead_id = %s", [lead])
        su.execute("update private.chat_tx_lead set fill_worker = 'w', fill_token = gen_random_uuid(),"
                   " fill_until = now() + interval '5 minutes' where lead_id = %s", [f])
        w1, w2 = with_transcripts(su, w)

        def cap(n: float) -> None:
            su.execute(*tx_flag(cap_mb=n * s / 1048576))

        def holding() -> set[str]:
            return {x[0] for x in su.execute("select distinct lead_id from private.chat_tx_call").fetchall()}

        # w's call needs room: the leads nobody asked about go first, oldest newest call first; never w itself,
        # though its calls are the oldest of all
        cap(6.5)
        first = store(su, w, big(w1))
        after_first = holding()
        # w's second call: then the asked leads by oldest question, never one read in the last 10 minutes or
        # one with a live fill lease (f's question is the oldest of all)
        cap(5.2)
        second = store(su, w, big(w2))
        after_second = holding()
        evicted = usage(su)["tx_evicted"]
        lead_rows = su.execute("select lead_id, calls_stored, bytes from private.chat_tx_lead"
                               " where lead_id in (%s, %s, %s, %s)", [u_old, u_new, k_old, k_new]).fetchall()
        total = su.execute("select sum(bytes) from private.chat_tx_call").fetchone()[0]
        # nothing evictable is left: the fill's calls do not fit, are not stored, and wait a day
        su.execute(f"update private.chat_tx_lead set last_used_at = {at(minutes=-1)} where lead_id = %s", [w])
        cap(3.5)
        with_transcripts(su, u_old, (2,))
        rid = asked(su, world, "pa_a1", u_old)
        p = plan(su, rid)
        over = put(su, rid, p["fill_token"], [big(f"C-{u_old}-1"), big(f"C-{u_old}-2")])
        misses = su.execute(f"select call_id, reason, retry_after = {at(days=1)} from private.chat_tx_miss"
                            " order by call_id").fetchall()
        final = holding()
    assert first == {"result": "stored", "evicted": 2} and after_first == {k_old, k_new, r, f, w}
    assert second == {"result": "stored", "evicted": 2} and after_second == {r, f, w}
    assert evicted == 4 and total <= 0.9 * 5.2 * s
    assert sorted(lead_rows) == [(lead, 0, 0) for lead in sorted((u_old, u_new, k_old, k_new))]  # rows stay
    assert p["fill"] == "claimed"
    assert over == {"stored": 0, "refused": {"over_cap": 2}, "over_cap": True, "db_full": False, "evicted": 0}
    assert misses == [(f"C-{u_old}-1", "over_fill_cap", True), (f"C-{u_old}-2", "over_fill_cap", True)]
    assert final == {r, f, w}


def test_two_writers_cannot_both_pass_the_cap(db_url, su):
    (a,) = with_transcripts(su, LEAD2, (1,))
    (b,) = with_transcripts(su, OTHER, (1,))
    su.execute(*tx_flag(recent_days=30))  # the fixture's calls are about 29 days old
    with su.transaction(force_rollback=True):
        store(su, LEAD2, big(a))
        s = su.execute("select bytes from private.chat_tx_call").fetchone()[0]
    su.execute(*tx_flag(recent_days=30, cap_mb=1.5 * s / MB))  # room for one call only
    results: dict[str, object] = {}
    with psycopg.connect(db_url, autocommit=True) as c1, psycopg.connect(db_url, autocommit=True) as c2:
        with c1.transaction():
            results["first"] = worker(c1, "select worker.chat_tx_handoff_put(%s)", [Jsonb([big(a)])])

            def second():
                results["second"] = worker(c2, "select worker.chat_tx_handoff_put(%s)", [Jsonb([big(b)])])

            thread = threading.Thread(target=second)
            thread.start()
            thread.join(1.0)
            assert thread.is_alive(), "the second writer should wait for the first to commit"
        thread.join(10)
    total = su.execute("select sum(bytes) from private.chat_tx_call").fetchone()[0]
    holding = {r[0] for r in su.execute("select lead_id from private.chat_tx_call").fetchall()}
    assert results["first"]["stored"] == 1 and results["second"]["stored"] == 1
    assert total <= 1.5 * s and holding == {OTHER}  # the second saw the first and evicted it
    assert usage(su)["tx_evicted"] == 1


def test_chat_tx_per_lead_cap(su, world):
    with su.transaction(force_rollback=True):
        rid, token = claimed(su, world)
        one, two, three = with_transcripts(su, LEAD, (1, 2, 3))  # call 3 is the oldest
        assert put(su, rid, token, [big(two, 30000)])["stored"] == 1
        b = su.execute("select bytes from private.chat_tx_call where call_id = %s", [two]).fetchone()[0]
        su.execute(*tx_flag(lead_max_kb=int(2.5 * b / 1024)))
        out = put(su, rid, token, [big(three, 30000), big(one, 30000)])  # newest first: one fits, three not
        stored = [x[0] for x in su.execute("select call_id from private.chat_tx_call order by call_id").fetchall()]
        miss = su.execute("select call_id, reason from private.chat_tx_miss").fetchall()
    assert out["stored"] == 1 and out["refused"] == {"lead_max": 1} and out["over_cap"] is False
    assert stored == [one, two] and miss == [(three, "over_fill_cap")]


FAKE_SIZE = """create or replace function private.chat_tx_db_bytes() returns bigint language sql volatile
               set search_path = '' as $$ select {}::bigint $$"""
MB = 1048576


def test_chat_tx_db_stop_line(su, world):
    with su.transaction(force_rollback=True):
        rid, token = claimed(su, world, recent_days=30)
        with_transcripts(su, LEAD2)
        su.execute(FAKE_SIZE.format(455 * MB))
        stopped = put(su, rid, token, [story(f"C-{LEAD}-1", "Alphamark")])
        finish(su, rid)
        rid2 = asked(su, world, "mgr_a", LEAD2)
        full_plan = plan(su, rid2)
        key2 = {"call_id": f"C-{LEAD2}-1", "transcript_id": f"TX-C-{LEAD2}-1", "masker": MASKER}
        full_want = worker(su, "select worker.chat_tx_handoff_want(%s)", [Jsonb([key2])])
        full_put = worker(su, "select worker.chat_tx_handoff_put(%s)", [Jsonb([story(f"C-{LEAD2}-1", "Deltamark")])])
        full_stats = worker(su, "select worker.chat_tx_stats()")
        # the flag's stop line is clamped: 10 MB means 300 MB
        su.execute(*tx_flag(recent_days=30, db_stop_mb=10))
        at_300 = worker(su, "select worker.chat_tx_handoff_want(%s)", [Jsonb([key2])])
        su.execute(FAKE_SIZE.format(300 * MB - 1))
        under = worker(su, "select worker.chat_tx_handoff_want(%s)", [Jsonb([key2])])
        rows = su.execute("select count(*) from private.chat_tx_call").fetchone()[0]
    assert stopped == {"stored": 0, "refused": {"db_full": 1}, "over_cap": False, "db_full": True, "evicted": 0}
    assert full_plan["fill"] == "db_full"
    assert full_want == {"want": []} and full_put["db_full"] is True and full_put["refused"] == {"db_full": 1}
    assert full_stats["db_full"] is True
    assert at_300 == {"want": []} and under == {"want": [f"C-{LEAD2}-1"]}
    assert rows == 0


DEFAULTS = {"use": False, "handoff": False, "fill": False, "cap_mb": 12, "cap_bytes": 12 * MB, "db_stop_mb": 455,
            "db_stop_bytes": 455 * MB, "recent_days": 10, "unasked_days": 10, "keep_days": 30, "lead_max_kb": 300,
            "lead_max_bytes": 300 * 1024, "user_fills_day": 10}


@pytest.mark.parametrize("value,expect", [
    (None, {}),
    ("on", {}),
    ([True], {}),
    ({"use": "true", "handoff": 1, "fill": True}, {"fill": True}),
    ({"cap_mb": 5000, "db_stop_mb": 200000, "recent_days": 99, "unasked_days": 0, "keep_days": 1, "lead_max_kb": 1,
      "user_fills_day": 500},
     {"cap_mb": 2000, "cap_bytes": 2000 * MB, "db_stop_mb": 100000, "db_stop_bytes": 100000 * MB, "recent_days": 30,
      "unasked_days": 1, "keep_days": 7, "lead_max_kb": 50, "lead_max_bytes": 50 * 1024, "user_fills_day": 50}),
    ({"cap_mb": -3, "db_stop_mb": 10, "recent_days": -1, "keep_days": 1000, "lead_max_kb": 99999,
      "user_fills_day": -5},
     {"cap_mb": 0, "cap_bytes": 0, "db_stop_mb": 300, "db_stop_bytes": 300 * MB, "recent_days": 0, "keep_days": 90,
      "lead_max_kb": 1000, "lead_max_bytes": 1000 * 1024, "user_fills_day": 0}),
    ({"cap_mb": "12", "db_stop_mb": None, "keep_days": "60", "use": True, "handoff": True},
     {"use": True, "handoff": True}),
    ({"cap_mb": 0.5}, {"cap_mb": 0.5, "cap_bytes": MB // 2}),
])
def test_chat_tx_conf_clamps_and_malformed_flag_is_off(su, value, expect):
    with su.transaction(force_rollback=True):
        if value is None:
            su.execute("delete from private.app_flag where name = 'chat_transcripts'")
        else:
            su.execute(*flag("chat_transcripts", value))
        conf = su.execute("select private.chat_tx_conf()").fetchone()[0]
    assert conf == {**DEFAULTS, **expect}


def test_the_deployed_flag_is_all_off(su):
    value = su.execute("select value from private.app_flag where name = 'chat_transcripts'").fetchone()[0]
    assert {k: value[k] for k in ("use", "handoff", "fill")} == {"use": False, "handoff": False, "fill": False}
    assert su.execute("select private.chat_tx_conf()").fetchone()[0] == DEFAULTS


# ---------------------------------------------------------------------------
# The analysis hand-off
# ---------------------------------------------------------------------------


def handoff_key(call_id: str, transcript_id: str | None = None, masker: str = MASKER) -> dict:
    return {"call_id": call_id, "transcript_id": transcript_id or f"TX-{call_id}", "masker": masker}


def test_handoff_want_rules(su):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag(recent_days=10))
        one, two = with_transcripts(su, LEAD)  # about 29 days old, nobody asked: not wanted
        (recent,) = with_transcripts(su, OTHER, (1,))
        su.execute(f"update private.call set started_at = {at(days=-2)} where call_id = %s", [recent])
        stored, old = with_transcripts(su, LEAD2)  # the lead has a stored call: its old calls are wanted
        store(su, LEAD2, story(stored, "Deltamark"))
        keys = [handoff_key(one), handoff_key(recent), handoff_key(stored), handoff_key(stored, masker="m2"),
                handoff_key(old), handoff_key(two, "TX-not-current"), handoff_key("C-NO-SUCH-CALL")]
        want = worker(su, "select worker.chat_tx_handoff_want(%s)", [Jsonb(keys)])
        su.execute("select private.chat_tx_note_miss(%s, %s, 'not_found', " + at(days=7) + ")", [old, f"TX-{old}"])
        held = worker(su, "select worker.chat_tx_handoff_want(%s)", [Jsonb(keys)])
        su.execute(*tx_flag(recent_days=0))
        no_recent = worker(su, "select worker.chat_tx_handoff_want(%s)", [Jsonb(keys)])
        su.execute(*tx_flag(handoff=False))
        off = worker(su, "select worker.chat_tx_handoff_want(%s)", [Jsonb(keys)])
        for bad in (keys * 2, [{"call_id": one, "transcript_id": "x"}], [1], {"call_id": one}):
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                worker(su, "select worker.chat_tx_handoff_want(%s)", [Jsonb(bad)])
    assert want == {"want": [recent, stored, old]}  # the second masker version of a stored call is wanted
    assert held == {"want": [recent, stored]}
    assert no_recent == {"want": [stored]}
    assert off == {"want": []}


def test_handoff_put_takes_the_lead_from_the_call(su):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        (recent,) = with_transcripts(su, OTHER, (1,))
        su.execute(f"update private.call set started_at = {at(days=-1)} where call_id = %s", [recent])
        (old,) = with_transcripts(su, LEAD, (1,))
        out = worker(su, "select worker.chat_tx_handoff_put(%s)",
                     [Jsonb([story(recent, "Bravomark") | {"lead_id": LEAD}, story(old, "Alphamark"),
                             story(recent, "Bravomark", transcript_id="TX-not-current")])])
        again = worker(su, "select worker.chat_tx_handoff_put(%s)", [Jsonb([story(recent, "Bravomark")])])
        rows = su.execute("select call_id, lead_id, source from private.chat_tx_call").fetchall()
        lead_row = su.execute("select calls_stored, last_used_at from private.chat_tx_lead where lead_id = %s",
                              [OTHER]).fetchone()
        u = usage(su)
        su.execute(*tx_flag(handoff=False))
        off = worker(su, "select worker.chat_tx_handoff_put(%s)", [Jsonb([story(recent, "Bravomark")])])
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select worker.chat_tx_handoff_put(%s)", [Jsonb([story(recent, "Bravomark")] * 11)])
    assert out == {"stored": 1, "refused": {"not_wanted": 1, "transcript_changed": 1}, "over_cap": False,
                   "db_full": False}
    assert again["refused"] == {"already_stored": 1}
    assert rows == [(recent, OTHER, "analysis")] and lead_row == (1, None)  # stored, never asked about
    assert u["tx_handoff"] == 1
    assert off == {"stored": 0, "refused": {"off": 1}, "over_cap": False, "db_full": False}


# ---------------------------------------------------------------------------
# Reading: rank and order, the call index
# ---------------------------------------------------------------------------


def test_chat_transcript_rank_and_order(su, world):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        one, two, three = with_transcripts(su, LEAD, (1, 2, 3))
        store(su, LEAD, compact(one, ["L we spoke about the weekday batch", "A the mentor sessions run on saturday",
                                      "L fine"]))
        store(su, LEAD, compact(two, ["L my manager approved the budget", "A great, the cohort starts monday",
                                      "L the budget covers half the fee"]))
        store(su, LEAD, compact(three, ["L " + noise(4000, "a"), "A " + noise(4000, "b"), "L " + noise(4000, "c")]))
        rid = asked(su, world, question="What did they say about the budget?")
        ranked = transcript(su, rid, max_chars=200000)
        named = transcript(su, rid, call_nos=[1], max_chars=200000)
        cut = transcript(su, rid, max_chars=10000)
        finish(su, rid)
        rid2 = asked(su, world, question="And the?")  # no searchable word
        plain = transcript(su, rid2, max_chars=200000)
        for bad in ({"call_nos": [1, 2, 3, 4, 5, 6]}, {"call_nos": [0]}, {"call_nos": "1"}, {"max_chars": 9999},
                    {"max_chars": 200001}):
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                worker(su, "select worker.chat_transcript(%s, %s, %s)", [rid2, WORKER, Jsonb(bad)])

    def order(out):
        return [(p["call_id"], p["seq"]) for p in out["passages"]]

    assert set(ranked) == {"calls", "passages", "stored_calls", "total_calls"}
    assert order(ranked)[:3] == [(two, 1), (two, 3), (two, 2)]  # the budget passages first, then newer call
    assert ranked["passages"][0]["rank"] > 0 and ranked["passages"][2]["rank"] == 0
    assert order(ranked)[3:] == [(one, 1), (one, 2), (one, 3), (three, 1), (three, 2), (three, 3)]
    assert order(named)[:3] == [(one, 1), (one, 2), (one, 3)]  # the named call first
    assert order(cut) == order(ranked)[:len(order(cut))] and sum(len(p["text"]) for p in cut["passages"]) <= 10000
    assert len(cut["passages"]) < len(ranked["passages"])
    assert order(plain) == [(two, 1), (two, 2), (two, 3), (one, 1), (one, 2), (one, 3), (three, 1), (three, 2),
                            (three, 3)]
    p = ranked["passages"][0]
    assert set(p) == {"call_id", "call_no", "started_at", "seq", "at_s", "text", "rank"}
    assert p["text"] == "L my manager approved the budget\n" and p["at_s"] == 0 and p["call_no"] == 2
    assert ranked["passages"][1]["text"] == "L the budget covers half the fee" and ranked["passages"][1]["at_s"] == 60
    # the index: every call, oldest first, stored or why not
    calls = ranked["calls"]
    assert ranked["total_calls"] == 62 and len(calls) == 62 and ranked["stored_calls"] == 3
    assert [c["started_at"] for c in calls] == sorted(c["started_at"] for c in calls)
    first = next(c for c in calls if c["call_id"] == one)
    assert first == {"call_id": one, "call_no": 1, "started_at": first["started_at"], "duration_ms": 420000,
                     "connected": True, "stored": True, "parts": 3, "chars": len(
                         "L we spoke about the weekday batch\nA the mentor sessions run on saturday\nL fine"),
                     "missing_reason": None}
    assert {c["missing_reason"] for c in calls if c["call_id"] not in (one, two, three)} == {"no_transcript"}


def test_chat_transcript_reads_nothing_while_use_is_off(su, world):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        for call_id in with_transcripts(su, LEAD):
            store(su, LEAD, story(call_id, "Alphamark"))
        rid = asked(su, world)
        su.execute(*tx_flag(use=False))
        out = transcript(su, rid)
    assert out["passages"] == [] and out["stored_calls"] == 0
    assert "Alphamark" not in json.dumps(out)


# ---------------------------------------------------------------------------
# Retention, erasure
# ---------------------------------------------------------------------------


def test_prune_chat_tx(su):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag(cap_mb=1))

        def stored(lead, n=(1,), **call):
            ids = with_transcripts(su, lead, n)
            for call_id in ids:
                assert store(su, lead, story(call_id, "Echomark") | call)["result"] == "stored"
            return ids

        def used(lead, when):
            su.execute(f"update private.chat_tx_lead set last_used_at = {when} where lead_id = %s", [lead])

        (unasked_old,) = stored("T-A1-002")  # its call is about 29 days old
        (recent,) = with_transcripts(su, "T-A1-003", (1,))
        su.execute(f"update private.call set started_at = {at(days=-2)} where call_id = %s", [recent])
        store(su, "T-A1-003", story(recent, "Echomark"))
        stored("T-A1-004")
        used("T-A1-004", at(days=-31))
        stored("T-A1-005")
        used("T-A1-005", at(days=-5))
        moved, superseded = stored(LEAD, (1, 2))
        su.execute("update private.call set lead_id = 'T-A2-003' where call_id = %s", [moved])
        su.execute("update private.call set transcript_id = 'TX-newer' where call_id = %s", [superseded])
        stored("T-A2-001", masker="m0")
        stored("T-A2-002")
        su.execute("update private.lead set removed_at = now() where lead_id = 'T-A2-002'")
        for lead in (LEAD, "T-A2-001", "T-A2-002"):
            used(lead, at(days=-1))
        (gone_miss,) = with_transcripts(su, "T-A2-004", (1,))
        (changed_miss,) = with_transcripts(su, "T-B1-001", (1,))
        (live_miss,) = with_transcripts(su, "T-B1-002", (1,))
        su.execute("select private.chat_tx_note_miss(%s, %s, 'not_found', " + at(days=-31) + ")",
                   [gone_miss, f"TX-{gone_miss}"])
        su.execute("select private.chat_tx_note_miss(%s, 'TX-old', 'not_found', " + at(days=3) + ")", [changed_miss])
        su.execute("select private.chat_tx_note_miss(%s, %s, 'masking_refused', 'infinity')",
                   [live_miss, f"TX-{live_miss}"])
        su.execute("""insert into private.chat_tx_lead (lead_id, fetched_on, fill_worker, fill_token, fill_until)
                      values ('T-B1-003', date '2026-11-29', null, null, null),
                             ('T-S-001', date '2026-12-02', null, null, null),
                             ('T-S-002', date '2026-11-20', 'w', gen_random_uuid(), now() + interval '1 minute')""")
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select worker.prune_chat_tx('M 1')")
        out = worker(su, "select worker.prune_chat_tx(%s)", [MASKER])
        calls_left = sorted(r[0] for r in su.execute("select lead_id from private.chat_tx_call").fetchall())
        misses_left = [r[0] for r in su.execute("select call_id from private.chat_tx_miss").fetchall()]
        leads_left = sorted(r[0] for r in su.execute("select lead_id from private.chat_tx_lead").fetchall())
        # then the trim: over the cap, down to 90% of it, the never-asked lead first
        su.execute(*tx_flag(cap_mb=0.0001))
        trimmed = worker(su, "select worker.prune_chat_tx(%s)", [MASKER])
        after_trim = su.execute("select count(*) from private.chat_tx_call").fetchone()[0]
    assert out == {"chat_tx_unasked": 1, "chat_tx_expired": 1, "chat_tx_stale": 4, "chat_tx_miss": 2,
                   "chat_tx_lead": 6, "chat_tx_evicted": 0}
    assert unasked_old and calls_left == ["T-A1-003", "T-A1-005"]
    assert misses_left == [live_miss]
    assert leads_left == ["T-A1-003", "T-A1-005", "T-S-001", "T-S-002"]
    assert trimmed["chat_tx_evicted"] == 2 and after_trim == 0


def test_chat_tx_erasure_cascades(su):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        one, two, three = with_transcripts(su, LEAD, (1, 2, 3))
        store(su, LEAD, story(one, "Alphamark"))
        store(su, LEAD, story(two, "Alphamark"))
        su.execute("select private.chat_tx_note_miss(%s, %s, 'not_found', 'infinity')", [three, f"TX-{three}"])
        su.execute("insert into private.chat_group_cache (lead_id, computed_on, opts, payload)"
                   " values (%s, '2026-12-02', '{}', null)", [LEAD])
        su.execute("delete from private.call where call_id = %s", [two])  # call 1 holds the fixture's items
        after_call = su.execute("select call_id from private.chat_tx_call").fetchall()
        su.execute("delete from private.lead where lead_id = %s", [LEAD])
        left = [su.execute(f"select count(*) from private.{t}").fetchone()[0] for t in TX_TABLES]
    assert after_call == [(one,)]
    assert left == [0, 0, 0, 0]


# ---------------------------------------------------------------------------
# Catalog, grants, progress, status
# ---------------------------------------------------------------------------


def test_chat_tx_tables_rls_on_no_policies_no_grants(su):
    for table in (*TX_TABLES, "chat_group_cache_reset"):
        rls, owner = su.execute(
            "select relrowsecurity, pg_get_userbyid(relowner) from pg_class where oid = %s::regclass",
            [f"private.{table}"]).fetchone()
        assert rls and owner == "hub_api", table
        assert su.execute("select count(*) from pg_policies where schemaname = 'private' and tablename = %s",
                          [table]).fetchone()[0] == 0
        for role in (*API_ROLES, "hub_worker"):
            for privilege in ("select", "insert", "update", "delete", "truncate"):
                assert not su.execute("select has_table_privilege(%s, %s, %s)",
                                      [role, f"private.{table}", privilege]).fetchone()[0], (role, table, privilege)
    for name in ("chat_tx_lead", "chat_tx_call", "chat_tx_miss", "chat_transcripts"):
        assert su.execute("select to_regclass(%s)", [f"worker.{name}"]).fetchone()[0] is None


@pytest.mark.parametrize("signature", WORKER_TX)
def test_chat_tx_functions_hub_worker_only(su, signature):
    oid = su.execute("select %s::regprocedure::oid", [signature]).fetchone()[0]
    owner, secdef, config = su.execute(
        "select pg_get_userbyid(proowner), prosecdef, proconfig from pg_proc where oid = %s", [oid]).fetchone()
    assert owner == "hub_api" and secdef and config == ['search_path=""']
    for role in API_ROLES:
        assert not su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0]
    assert su.execute("select has_function_privilege('hub_worker', %s, 'execute')", [oid]).fetchone()[0]


def test_chat_tx_helpers_reach_no_role(su):
    rows = su.execute("""select p.oid, p.oid::regprocedure::text from pg_proc p
                         join pg_namespace n on n.oid = p.pronamespace
                         where n.nspname = 'private' and (p.proname like 'chat\\_tx\\_%%'
                                                          or p.proname = 'chat_recheck')""").fetchall()
    assert len(rows) == 10
    rows.append(su.execute("select 'private.chat_group_cache_clear()'::regprocedure::oid,"
                           " 'private.chat_group_cache_clear()'").fetchone())
    for oid, signature in rows:
        for role in (*API_ROLES, "hub_worker"):
            assert not su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0], \
                (role, signature)


def test_no_browser_role_reaches_the_store(as_user):
    for fn in ("worker.chat_transcript(1, 'w', '{}')", "worker.chat_tx_plan(1, 'w', '{\"masker\": \"m1\"}')",
               "worker.chat_tx_stats()", "private.chat_tx_conf()"):
        with pytest.raises(ApiError) as info:
            as_user("admin").query(f"select {fn}")
        assert info.value.sqlstate == "42501", fn
    with pytest.raises(ApiError) as info:
        as_user("admin").query("select count(*) from private.chat_tx_call")
    assert info.value.sqlstate == "42501"


def test_chat_heartbeat_accepts_the_new_progress_steps(as_user, su):
    rid = as_user("pa_a1").call("chat_ask", p_lead_id=LEAD, p_question="What next?", p_client_key=key())["request_id"]
    worker(su, "select worker.chat_claim(%s, 180, 180)", [WORKER])
    out = worker(su, "select worker.chat_heartbeat(%s, %s, 120, 'fetching', %s)",
                 [rid, WORKER, Jsonb({"tx_missing": 3, "waiting": True})])
    poll = as_user("pa_a1").call("chat_poll", p_request_id=rid)
    worker(su, "select worker.chat_heartbeat(%s, %s, 120, 'transcripts', %s)",
           [rid, WORKER, Jsonb({"tx_calls": 5, "tx_total": 6})])
    poll2 = as_user("pa_a1").call("chat_poll", p_request_id=rid)
    for bad in ("bogus", "queued", "finished"):
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select worker.chat_heartbeat(%s, %s, 60, %s)", [rid, WORKER, bad])
    with pytest.raises(psycopg.errors.CheckViolation):
        su.execute("update private.chat_request set progress = 'bogus' where request_id = %s", [rid])
    assert out == {"held": True, "cancel_requested": False}
    assert (poll["progress"], poll["progress_detail"]) == ("fetching", {"tx_missing": 3, "waiting": True})
    assert (poll2["progress"], poll2["progress_detail"]) == ("transcripts", {"tx_calls": 5, "tx_total": 6})


@pytest.mark.parametrize("use,tx_on,expect", [
    (False, True, False), (True, None, False), (True, False, False), (True, "true", False), (True, True, True)])
def test_chat_status_transcripts_key(as_user, use, tx_on, expect):
    detail = status_detail(**({} if tx_on is None else {"tx_on": tx_on}))
    status = as_user("pa_a1").call("chat_open", rollback=True, setup=[tx_flag(use=use), (STATE_SQL, [Jsonb(detail)])],
                                   p_lead_id=LEAD)["status"]
    assert status["transcripts"] is expect and status["available"] is True
    assert set(status) == {"available", "reason", "until", "opens_at", "user_left_today", "user_day_max",
                           "typical_wait_s", "pending_lead_id", "transcripts"}


def test_chat_tx_stats_counts_only(su, world):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        for call_id in with_transcripts(su, LEAD):
            store(su, LEAD, story(call_id, "Alphamark"))
        stats = worker(su, "select worker.chat_tx_stats()")
    assert set(stats) == {"leads", "calls", "bytes", "cap_mb", "cap_bytes", "share", "db_bytes", "db_stop_mb",
                          "db_full", "use", "handoff", "fill", "misses", "fills_live", "today"}
    assert (stats["leads"], stats["calls"], stats["use"], stats["db_full"]) == (1, 2, True, False)
    assert 0 < stats["share"] < 1 and stats["bytes"] > 0 and stats["db_bytes"] > 0
    assert set(stats["today"]) == {"fills", "fill_failed", "bq_bytes", "handoff", "evicted", "answers_used"}
    assert "C-" not in json.dumps(stats) and "T-" not in json.dumps(stats)


# ---------------------------------------------------------------------------
# The group figures' cache
# ---------------------------------------------------------------------------

FAKE_COHORT = """create or replace function private.chat_cohort(p_lead_id text, p_min integer, p_cell integer)
returns jsonb language plpgsql volatile set search_path = '' as $$
begin
  perform set_config('hub.test_cohort_calls',
    (coalesce(nullif(current_setting('hub.test_cohort_calls', true), ''), '0')::integer + 1)::text, false);
  return case when p_min = 20 then null
              else '{"basis": {"kind": "persona", "persona_code": "P09"}, "leads": 40}'::jsonb end;
end $$"""
FAKE_REPLIES = """create or replace function private.chat_peer_replies(p_lead_id text, p_basis jsonb, p_cell integer)
returns jsonb language sql stable set search_path = '' as $$
  select '[{"theme_code": "OBJ_C01", "theme_label": null, "reply_summary": "Invented reply summary"}]'::jsonb $$"""


def group(conn, rid: int, opts=None, worker_id: str = WORKER):
    return worker(conn, "select worker.chat_group(%s, %s, %s)", [rid, worker_id, Jsonb(opts or {})])


def cohort_calls(conn) -> int:
    return int(conn.execute(
        "select coalesce(nullif(current_setting('hub.test_cohort_calls', true), ''), '0')").fetchone()[0])


def test_chat_group_is_cached_per_lead_per_day(su, world):
    with su.transaction(force_rollback=True):
        su.execute(FAKE_COHORT)
        su.execute(FAKE_REPLIES)
        rid = asked(su, world)
        first = group(su, rid)
        n = [cohort_calls(su)]
        second = group(su, rid)
        n.append(cohort_calls(su))
        group(su, rid, {"min": 40})
        group(su, rid, {"min": 40})
        n.append(cohort_calls(su))
        none_first = group(su, rid, {"min": 20})
        none_again = group(su, rid, {"min": 20})  # a null result is cached too
        n.append(cohort_calls(su))
        cached = su.execute("select computed_on::text, opts, payload from private.chat_group_cache"
                            " where lead_id = %s", [LEAD]).fetchone()
        group(su, rid)  # back to the default options: computed again
        su.execute(*flag("chat_peer_replies", False))
        stripped = group(su, rid)  # from the cache, the flag read now
        su.execute(*flag("chat_peer_replies", "true"))
        not_bool = group(su, rid)
        su.execute(*flag("chat_peer_replies", True))
        back = group(su, rid)
        n.append(cohort_calls(su))
        su.execute(*flag("clock_override", "2026-12-03T12:00:00+05:30"))
        group(su, rid)  # the next IST day: computed again
        n.append(cohort_calls(su))
    assert first == second and first["peer_replies"][0]["reply_summary"] == "Invented reply summary"
    assert n == [1, 1, 2, 3, 4, 5]
    assert none_first is None and none_again is None
    assert cached == ("2026-12-02", {"min": 20, "cell": 10}, None)
    assert "peer_replies" not in stripped and "peer_replies" not in not_bool and back == first


def test_chat_group_rechecks_before_the_cache(su, world):
    with su.transaction(force_rollback=True):
        su.execute(FAKE_COHORT)
        rid = asked(su, world)
        assert group(su, rid)["leads"] == 40
        lost_fence = group(su, rid, worker_id="someone-else")
        su.execute("update private.lead set owner_person_id = %s, manager_person_id = %s where lead_id = %s",
                   [world.person_ids["pa_b1"], world.person_ids["mgr_b"], LEAD])
        refused = group(su, rid)
        state = su.execute("select state, fail_reason from private.chat_request where request_id = %s",
                           [rid]).fetchone()
        cached = su.execute("select count(*) from private.chat_group_cache").fetchone()[0]
        n = cohort_calls(su)
    assert lost_fence is None
    assert refused == {"refused": "scope_lost"} and state == ("refused", "scope_lost")
    assert cached == 1 and n == 1  # the cached row was there; nothing of it was returned


# a peer reply from LEAD2 while it is a live peer (as the real function filters erased and removed leads)
FAKE_LIVE_REPLIES = """create or replace function
  private.chat_peer_replies(p_lead_id text, p_basis jsonb, p_cell integer)
returns jsonb language sql stable set search_path = '' as $$
  select coalesce(jsonb_agg(jsonb_build_object('theme_code', 'OBJ_C01', 'theme_label', null,
                                               'reply_summary', 'Invented peer reply number 7')), '[]'::jsonb)
    from private.lead l
   where l.lead_id = '%s' and l.removed_at is null
     and not exists (select 1 from private.erasure_suppression s where s.lead_id = l.lead_id) $$""".replace(
    "%s", LEAD2)


@pytest.mark.parametrize("how", ["erase", "remove", "delete"])
def test_the_group_cache_forgets_an_erased_removed_or_deleted_peer(su, world, how):
    with su.transaction(force_rollback=True):
        su.execute(FAKE_COHORT)
        su.execute(FAKE_LIVE_REPLIES)
        rid = asked(su, world)
        first = group(su, rid)
        cached = json.dumps(su.execute("select payload from private.chat_group_cache where lead_id = %s",
                                       [LEAD]).fetchone()[0])
        if how == "erase":
            su.execute("insert into private.erasure_suppression (lead_id, requested_by)"
                       " values (%s, 'test')", [LEAD2])
        elif how == "remove":
            su.execute("update private.lead set removed_at = now() where lead_id = %s", [LEAD2])
        else:
            su.execute("delete from private.lead where lead_id = %s", [LEAD2])
        left = su.execute("select count(*) from private.chat_group_cache").fetchone()[0]
        again = group(su, rid)  # the same IST day
        n = cohort_calls(su)
        recached = json.dumps(su.execute("select payload from private.chat_group_cache where lead_id = %s",
                                         [LEAD]).fetchone()[0])
    assert "Invented peer reply number 7" in json.dumps(first) and "Invented peer reply number 7" in cached
    assert left == 0 and n == 2
    assert "Invented peer reply number 7" not in json.dumps(again) and again["peer_replies"] == []
    assert "Invented peer reply number 7" not in recached


def test_the_group_cache_never_serves_a_row_computed_before_the_last_reset(su, world):
    with su.transaction(force_rollback=True):
        su.execute(FAKE_COHORT)
        rid = asked(su, world)
        group(su, rid)
        group(su, rid)
        before = cohort_calls(su)
        # a computation that raced with an erasure: its row is still there, but older than the reset
        su.execute("update private.chat_group_cache_reset set reset_at = clock_timestamp()")
        group(su, rid)
        after = cohort_calls(su)
        group(su, rid)
        settled = cohort_calls(su)
        # an unrelated lead update does not clear the cache
        su.execute("update private.lead set removed_at = removed_at where lead_id = %s", [LEAD2])
        group(su, rid)
        untouched = cohort_calls(su)
    assert (before, after, settled, untouched) == (1, 2, 2, 2)


def test_prune_chat_deletes_old_group_cache_rows(su):
    with su.transaction(force_rollback=True):
        for lead, day in ((LEAD, "2026-11-29"), (LEAD2, "2026-11-30"), (OTHER, "2026-12-02")):
            su.execute("insert into private.chat_group_cache (lead_id, computed_on, opts) values (%s, %s, '{}')",
                       [lead, day])
        out = worker(su, "select worker.prune_chat(30)")
        left = sorted(r[0] for r in su.execute("select lead_id from private.chat_group_cache").fetchall())
    assert out["chat_group_cache"] == 1 and left == sorted([LEAD2, OTHER])


# ---------------------------------------------------------------------------
# The down file
# ---------------------------------------------------------------------------


def test_the_down_file_undoes_only_this_migration_and_the_up_file_restores_it(su, world):
    with su.transaction(force_rollback=True):
        su.execute(*tx_flag())
        (one,) = with_transcripts(su, LEAD, (1,))
        store(su, LEAD, story(one, "Alphamark"))
        rid = asked(su, world)
        worker(su, "select worker.chat_heartbeat(%s, %s, 60, 'fetching')", [rid, WORKER])
        su.execute(DOWN.read_text(encoding="utf-8"))
        assert [su.execute("select to_regclass(%s)", [f"private.{t}"]).fetchone()[0] for t in TX_TABLES] == [None] * 4
        assert su.execute("select to_regclass('private.chat_group_cache_reset')").fetchone()[0] is None
        assert su.execute("select count(*) from pg_trigger where tgname in ('chat_group_cache_erasure',"
                          " 'chat_group_cache_lead_removed', 'chat_group_cache_lead_deleted')").fetchone()[0] == 0
        assert su.execute("select count(*) from pg_proc where proname like 'chat\\_tx\\_%%' or proname in"
                          " ('chat_transcript', 'chat_recheck', 'prune_chat_tx')").fetchone()[0] == 0
        assert su.execute("select progress from private.chat_request where request_id = %s", [rid]).fetchone()[0] \
            == "reading"
        assert su.execute("select count(*) from information_schema.columns where table_schema = 'private'"
                          " and table_name in ('chat_usage', 'chat_user_day')"
                          " and (column_name like 'tx\\_%%' or column_name = 'fills')").fetchone()[0] == 0
        assert su.execute("select count(*) from private.app_flag where name = 'chat_transcripts'").fetchone()[0] == 0
        # chat as before: the old steps, no status key, the group computed each time, three prune counts
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            worker(su, "select worker.chat_heartbeat(%s, %s, 60, 'fetching')", [rid, WORKER])
        assert worker(su, "select worker.chat_heartbeat(%s, %s, 60, 'asking')", [rid, WORKER])["held"] is True
        with acting(su, world.users["pa_a1"]) as conn:
            status = conn.execute("select api.chat_open(%s)", [LEAD]).fetchone()[0]["status"]
        assert "transcripts" not in status
        assert set(worker(su, "select worker.prune_chat(90)")) == {"chat_request", "chat_user_day", "chat_usage"}
        group(su, rid)
        assert su.execute("select count(*) from private.chat_request").fetchone()[0] == 1  # chat turns stay
        assert su.execute("select count(*) from private.access_log where action = 'chat_ask'").fetchone()[0] == 1
        su.execute(UP.read_text(encoding="utf-8"))
        assert [su.execute("select to_regclass(%s)", [f"private.{t}"]).fetchone()[0] for t in TX_TABLES] == [
            f"private.{t}" for t in TX_TABLES]
        assert su.execute("select private.chat_tx_conf()").fetchone()[0] == DEFAULTS
        for signature in WORKER_TX:
            assert su.execute("select has_function_privilege('hub_worker', %s, 'execute')",
                              [signature]).fetchone()[0], signature
        assert worker(su, "select worker.chat_heartbeat(%s, %s, 60, 'transcripts')", [rid, WORKER])["held"] is True


def view_columns(conn, name: str) -> list[str]:
    return [r[0] for r in conn.execute(
        "select column_name from information_schema.columns where table_schema = %s and table_name = %s"
        " order by ordinal_position", name.split(".")).fetchall()]


def test_the_worker_ledger_view_shows_every_column_up_and_down(su):
    assert view_columns(su, "worker.chat_usage") == view_columns(su, "private.chat_usage")
    assert {"tx_fills", "tx_fill_failed", "tx_bq_bytes", "tx_handoff", "tx_evicted"} <= set(
        view_columns(su, "worker.chat_usage"))
    with su.transaction(force_rollback=True):
        su.execute(DOWN.read_text(encoding="utf-8"))
        assert view_columns(su, "worker.chat_usage") == view_columns(su, "private.chat_usage")
        assert "tx_fills" not in view_columns(su, "worker.chat_usage")
        assert su.execute("select has_table_privilege('hub_worker', 'worker.chat_usage', 'select')").fetchone()[0]
        for role in API_ROLES:
            assert not su.execute("select has_table_privilege(%s, 'worker.chat_usage', 'select')",
                                  [role]).fetchone()[0]
        su.execute(UP.read_text(encoding="utf-8"))
        assert view_columns(su, "worker.chat_usage") == view_columns(su, "private.chat_usage")
    assert su.execute("select has_table_privilege('hub_worker', 'worker.chat_usage', 'select')").fetchone()[0]
