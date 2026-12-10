"""Today's call list and the pre-call brief (migration 20261216002300_call_list): the ranking rules
(each with a lead just inside and one just outside), group and in-group order, the cap and p_all,
the "Called" tick, scope, the team table, the brief and its fallbacks, the reply summary and its
filters, the trigger that keeps the newest call's signal, the nightly prune and the down file.

Every row is invented. The module adds its own manager, two advisors and their leads (ids CL-...)
and removes them afterwards; changes made inside a test run in rolled-back transactions."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from helpers import IST, ROOT, TODAY, Api, ApiError, User, email_of, expect_error, uid

NEW = "20261216002300_call_list.sql"
UP = ROOT / "supabase" / "migrations" / NEW
DOWN = ROOT / "supabase" / "migrations_down" / NEW

POD = "Pod West"
PERSONA = "P07"
BAND, DOMAIN = "Band Q", "Domain Q"
THEME, THEME2 = "OBJ_C07", "OBJ_C08"
ROW_KEYS = {"rank", "lead_id", "group", "reason", "facts", "persona_code", "persona_suggested", "status_bucket",
            "last_connected_at", "owner_person_id"}
LIST_KEYS = {"today", "cap", "total", "shown", "called_today", "next_refresh_at", "rows"}
BRIEF_KEYS = {"today", "lead_id", "persona_code", "persona_suggested", "status_bucket", "lead_status", "analysed",
              "last_call", "promise", "words", "expect", "worked"}


def day(n: int) -> date:
    """n days before the fixture's today (negative: after)."""
    return TODAY - timedelta(days=n)


def at(n: int, hour: int = 10, minute: int = 0) -> datetime:
    return datetime.combine(day(n), time(hour, minute), IST)


# The list cl_pa should see, in order: (lead id, group, reason).
ORDER = [
    ("CL-P1", "promise", "promise_mine_overdue"),  # due 30 Nov
    ("CL-P3", "promise", "promise_mine_overdue"),  # due 1 Dec, the advisor's own first
    ("CL-P2", "promise", "promise_theirs_due"),  # due 1 Dec, the lead's
    ("CL-P4", "promise", "promise_mine_today"),  # default due: 2 working days after Monday 30 Nov
    ("CL-C1", "callback", "callback_asked"),  # asked for 25 Nov: 7 days ago, just inside
    ("CL-C6", "callback", "recontact_date"),  # 29 Nov
    ("CL-C4", "callback", "followup_date"),  # today
    ("CL-S2", "signal", "discount_asked"),  # discount asked on a call 7 days ago, just inside
    ("CL-S1", "signal", "ready_to_enrol"),
    ("CL-N1", "new", "new_lead"),  # entry 1 Dec
    ("CL-N2", "new", "new_lead"),  # entry 28 Nov
    ("CL-N3", "new", "new_lead"),  # no entry date: last
    ("CL-K1", "cold", "cold"),  # Interested, 3 days
    ("CL-K8", "cold", "cold"),  # Interested, 3 days: tie broken on the lead id
    ("CL-K2", "cold", "cold"),  # Interested, 14 days, just inside
    ("CL-K5", "cold", "cold"),  # Follow up, 4 days
    ("CL-K6", "cold", "cold"),  # Discovery call done, 3 days
    ("CL-K7", "cold", "cold"),  # Interested, 3 days, dialled today without connecting: bottom
]
OFF_LIST = ["CL-P5", "CL-P6", "CL-P7", "CL-C2", "CL-C3", "CL-C5", "CL-C7", "CL-S3", "CL-K3", "CL-K4", "CL-K9",
            "CL-X1", "CL-X2", "CL-X3", "CL-X4", "CL-X5", "CL-X6", "CL-X7", "CL-X8", "CL-BR"]

PEERS = [f"CL-PEER-{n:02d}" for n in range(1, 33)]
# Reply summaries on peers 01..06 for the theme, newest first; only REPLY_OK may be shown.
REPLY_OK = "Walked through the weekend plan and how it fits their week"
PEER_REPLIES = [
    ("advanced", "Offered a 10 point waiver on the plan"),  # a digit
    ("advanced", "Explained the fee in rupees for each month"),  # a currency word
    ("advanced", "Shared the plan in " + chr(8377) + " terms"),  # a currency sign
    ("pushback", "A clean reply that met pushback"),  # not advanced
    ("advanced", REPLY_OK),
    ("advanced", "An older clean reply that is never chosen"),
]


@pytest.fixture(scope="module")
def cl(db_url, world):
    """The module's people and leads, committed; removed at the end."""
    with psycopg.connect(db_url, autocommit=True) as su:
        ids: dict[str, int] = {}
        people = [("mgr_c", "Fixture Manager C", "L4", None), ("pa_c1", "Fixture Advisor C1", "L2", "mgr_c"),
                  ("pa_c2", "Fixture Advisor C2", "L2", "mgr_c")]
        for key, name, level, manager in people:
            ids[key] = su.execute(
                """insert into private.person (email, name, pa_name, manager_email, level, role_hr, pod, is_active)
                   values (%s, %s, %s, %s, %s, 'IC', %s, true) returning person_id""",
                [email_of(key), name, name, email_of(manager) if manager else None, level, POD]).fetchone()[0]
            su.execute("insert into private.app_user (user_id, email, person_id, app_role, is_active) "
                       "values (%s, %s, %s, 'pa', true)", [uid(key), email_of(key), ids[key]])
        su.execute("insert into app.persona (pid, name) values (%s, 'Fixture persona 7')", [PERSONA])
        su.execute("insert into app.taxonomy_label (code, kind, label) values (%s, 'objection', 'Fixture objection "
                   "seven'), (%s, 'objection', 'Fixture objection eight')", [THEME, THEME2])
        build_leads(su, ids)
        build_brief(su, ids)
        users = {
            "mgr_c": User("mgr_c", email_of("mgr_c"), uid("mgr_c"), "manager"),
            "pa_c1": User("pa_c1", email_of("pa_c1"), uid("pa_c1"), "pa"),
            "pa_c2": User("pa_c2", email_of("pa_c2"), uid("pa_c2"), "pa"),
        }
        yield {"ids": ids, "users": users}
        su.execute("delete from private.lead where lead_id like 'CL-%'")
        su.execute("delete from private.app_user where user_id = any (%s)", [[uid(k) for k in ids]])
        su.execute("delete from private.person where person_id = any (%s)", [list(ids.values())])
        su.execute("delete from app.taxonomy_label where code in (%s, %s)", [THEME, THEME2])
        su.execute("delete from app.persona where pid = %s", [PERSONA])


def add_lead(su, lead_id: str, owner: int | None, manager: int | None, *, bucket="fu", stage="followup",
             attempts=3, connected: datetime | None = None, attempted: datetime | None = None, entry=date(2026, 10, 1),
             enrolled=False, followup=None, recontact=None, removed=None, persona="P04", pod=POD, band=None,
             domain=None):
    connected = at(20) if connected is None and attempts else connected
    attempted = connected if attempted is None else attempted
    su.execute(
        """insert into private.lead (lead_id, owner_person_id, manager_person_id, pod, lead_status, status_bucket,
               stage, entry_date, enrolled, n_attempts, n_connected, last_attempt_at, last_connected_at,
               followup_on, recontact_on, removed_at, experience_band, role_domain)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        [lead_id, owner, manager, pod, f"Synthetic status {bucket}", bucket, stage, entry, enrolled, attempts,
         1 if connected else 0, attempted if attempts else None, connected if attempts else None, followup,
         recontact, removed, band, domain])
    su.execute("insert into private.lead_persona (lead_id, persona_code, method) values (%s, %s, 'fixture')",
               [lead_id, persona])


def add_call(su, lead_id: str, call_id: str, started: datetime, *, card: dict | None = None, connected=True,
             minutes=18, version=1):
    su.execute("insert into private.call (call_id, lead_id, started_at, duration_ms, connected) "
               "values (%s, %s, %s, %s, %s)", [call_id, lead_id, started, minutes * 60000, connected])
    if card is not None:
        su.execute("insert into private.call_analysis (call_id, version, lead_id, card) values (%s, %s, %s, %s)",
                   [call_id, version, lead_id, Jsonb(card)])


def add_promise(su, lead_id: str, key: str, made_by: str, what: str, made_on: date, due_on: date | None):
    su.execute(
        """insert into private.promise (lead_id, promise_key, made_by, what, made_on, due_on, due_source)
           values (%s, %s, %s, %s, %s, %s, %s)""",
        [lead_id, key, made_by, what, made_on, due_on, "stated" if due_on else "default_2_working_days"])


def build_leads(su, ids):
    a, b, m = ids["pa_c1"], ids["pa_c2"], ids["mgr_c"]

    def lead(lead_id, **kw):
        add_lead(su, lead_id, a, m, **kw)

    # promises
    lead("CL-P1")
    add_promise(su, "CL-P1", "k1", "advisor", "Send the fee breakup in writing", day(5), day(2))
    lead("CL-P2")
    add_promise(su, "CL-P2", "k1", "lead", "decide on the batch", day(4), day(1))
    lead("CL-P3")
    add_promise(su, "CL-P3", "k1", "advisor", "Share the batch dates", day(4), day(1))
    lead("CL-P4")
    add_promise(su, "CL-P4", "k1", "advisor", "Send the sample schedule", date(2026, 11, 30), None)
    lead("CL-P5")  # default due 3 Dec: tomorrow
    add_promise(su, "CL-P5", "k1", "advisor", "Send the sample schedule", date(2026, 12, 1), None)
    lead("CL-P6")  # overdue but marked sent (the mark is added before each test)
    add_promise(su, "CL-P6", "k1", "advisor", "Send the brochure", day(6), day(3))
    lead("CL-P7")  # due tomorrow
    add_promise(su, "CL-P7", "k1", "advisor", "Send the brochure", day(1), day(-1))
    # callbacks
    lead("CL-C1", connected=at(9))
    add_call(su, "CL-C1", "CL-C1-c1", at(9), card={"summary": "s", "next_step": {"callback_on": str(day(7))}})
    lead("CL-C2")
    add_call(su, "CL-C2", "CL-C2-c1", at(10), card={"next_step": {"callback_on": str(day(8))}})
    lead("CL-C3", connected=at(1))  # a call connected on the day the lead asked for
    add_call(su, "CL-C3", "CL-C3-c1", at(3), card={"next_step": {"callback_on": str(day(1))}})
    lead("CL-C4", followup=day(0))
    lead("CL-C5", followup=day(-1))
    lead("CL-C6", stage="later", recontact=day(3))
    lead("CL-C7", stage="later", recontact=day(-1))  # parked: off even with an overdue promise
    add_promise(su, "CL-C7", "k1", "advisor", "Send the brochure", day(6), day(3))
    # buying signals
    lead("CL-S1", stage="rte")
    lead("CL-S2", connected=at(7))
    add_call(su, "CL-S2", "CL-S2-c1", at(7), card={"price": {"discount_asks": [{"quote": "q"}]}})
    lead("CL-S3")
    add_call(su, "CL-S3", "CL-S3-c1", at(8), card={"price": {"discount_asks": [{"quote": "q"}]}})
    # new leads
    lead("CL-N1", attempts=0, entry=day(1))
    lead("CL-N2", attempts=0, entry=day(4))
    lead("CL-N3", attempts=0, entry=None)
    # going cold
    lead("CL-K1", bucket="int", connected=at(3))
    lead("CL-K2", bucket="int", connected=at(14))
    lead("CL-K3", bucket="int", connected=at(2))
    lead("CL-K4", bucket="int", connected=at(15))
    lead("CL-K5", bucket="fu", connected=at(4))
    lead("CL-K6", bucket="dcd", connected=at(3))
    lead("CL-K7", bucket="int", connected=at(3), attempted=at(0, 10))
    lead("CL-K8", bucket="int", connected=at(3))
    lead("CL-K9", stage="later", connected=at(5))  # "call later" without a date: never cold
    # never on the list (each would be going cold otherwise)
    lead("CL-X1", bucket="ni", connected=at(4))
    lead("CL-X2", bucket="other", connected=at(4))
    lead("CL-X3", enrolled=True, connected=at(4))
    lead("CL-X4", stage="lost", connected=at(4))
    lead("CL-X5", stage="archived", connected=at(4))
    lead("CL-X6", stage="enrolled", connected=at(4))
    lead("CL-X7", connected=at(4), removed=at(1))
    lead("CL-X8", connected=at(0, 9))  # connected today: off, counted
    # the second advisor: one lead going cold
    add_lead(su, "CL-B1", b, m, bucket="fu", connected=at(5))


def build_brief(su, ids):
    """CL-BR (Not interested, so on no list) with calls, promises, quotes and objections, and 32
    enrolled peers of the same persona, experience band and role domain with no owner."""
    add_lead(su, "CL-BR", ids["pa_c1"], ids["mgr_c"], bucket="ni", persona=PERSONA, band=BAND, domain=DOMAIN)
    add_call(su, "CL-BR", "CL-BR-c1", at(12), card={"summary": "Analysis summary one"})
    add_call(su, "CL-BR", "CL-BR-c2", at(5), minutes=20, card={"summary": "Analysis summary two"})
    su.execute(
        "insert into private.lead_insight (lead_id, card) values ('CL-BR', %s)",
        [Jsonb({"call_summaries": [
            {"call_id": "CL-BR-c1", "started_at": at(12).isoformat(), "summary": "Insight summary one"},
            {"call_id": "CL-BR-c2", "started_at": at(5).isoformat(), "summary": "Talked through fees and the weekend"
                                                                               " batch"}]})])
    add_promise(su, "CL-BR", "k1", "advisor", "send the fee breakup in writing", day(6), day(2))
    add_promise(su, "CL-BR", "k2", "lead", "talk to the family", day(3), day(-2))
    items = [
        ("w1", "CL-BR-c1", 12, "pain", "PAIN_C01", "Four years in the same pay band.", True, "stated"),
        ("w2", "CL-BR-c2", 5, "motivation", "MOT_C01", "Weekends are the only time I have.", False, "stated"),
        ("w3", "CL-BR-c1", 12, "pain", "PAIN_C02", "An older quote that loses to newer ones.", False, "stated"),
        ("w4", "CL-BR-c2", 5, "pain", "PAIN_C01", "A long quote " + "that keeps going " * 6, True, "stated"),
        ("w5", "CL-BR-c2", 5, "pain", "PAIN_C01", "An advisor turn quote.", True, "advisor_turn"),
        ("w6", "CL-BR-c2", 5, "objection", THEME, "It is a big amount at one go.", True, "stated"),
        ("w7", "CL-BR-c1", 12, "objection", THEME, "Still a big amount for me.", False, "stated"),
    ]
    for key, call, n, kind, cat, quote, primary, source in items:
        su.execute(
            """insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind, category, quote,
                   is_primary, method, source)
               values (%s, 'CL-BR', %s, %s, %s, %s, %s, %s, 'fixture', %s)""",
            [f"CL-BR-{key}", call, at(n), kind, cat, quote, primary, source])
    for ex, call, theme, outcome, quote in (("x1", "CL-BR-c1", THEME, "pushback", "The fee is too high for now."),
                                            ("x2", "CL-BR-c2", THEME2, "advanced", "Will the batch suit me?")):
        su.execute(
            """insert into private.objection_exchange (exchange_id, lead_id, call_id, persona_code, objection_theme,
                   lead_quote, advisor_reply_summary, advisor_turn, outcome)
               values (%s, 'CL-BR', %s, %s, %s, %s, 'Own reply summary', 'Own advisor turn', %s)""",
            [f"CL-BR-{ex}", call, PERSONA, theme, quote, outcome])

    for n, peer in enumerate(PEERS, start=1):
        add_lead(su, peer, None, None, bucket="fu", stage="enrolled", enrolled=True, persona=PERSONA, band=BAND,
                 domain=DOMAIN, pod=None)
        su.execute("""insert into private.lead_item (item_id, lead_id, kind, category, quote, method)
                      values (%s, %s, 'pain', 'PAIN_C01', 'Peer quote pain', 'fixture')""", [f"{peer}-p", peer])
        if n <= 12:
            su.execute("""insert into private.lead_item (item_id, lead_id, kind, category, quote, method)
                          values (%s, %s, 'objection', %s, 'Peer quote objection', 'fixture')""",
                       [f"{peer}-o", peer, THEME])
        if n <= len(PEER_REPLIES):
            outcome, reply = PEER_REPLIES[n - 1]
            add_call(su, peer, f"{peer}-c1", datetime(2026, 8, 30 - n, 10, 0, tzinfo=IST))
            su.execute(
                """insert into private.objection_exchange (exchange_id, lead_id, call_id, persona_code,
                       objection_theme, lead_quote, advisor_reply_summary, advisor_turn, outcome, lead_enrolled)
                   values (%s, %s, %s, %s, %s, 'Peer quote exchange', %s, 'Peer advisor turn', %s, true)""",
                [f"{peer}-x", peer, f"{peer}-c1", PERSONA, THEME, reply, outcome])


@pytest.fixture(autouse=True)
def _cl_state(_clean_counters, cl, db_url):
    """Each test starts with no ticks and with CL-P6's promise marked sent."""
    with psycopg.connect(db_url, autocommit=True) as su:
        su.execute("delete from private.call_list_done")
        su.execute("insert into private.promise_mark (lead_id, promise_key, marked_by, mark) "
                   "values ('CL-P6', 'k1', %s, 'sent')", [uid("pa_c1")])
    yield


def api(conn, cl, key: str) -> Api:
    return Api(conn, cl["users"][key])


def order(result) -> list[tuple[str, str, str]]:
    return [(r["lead_id"], r["group"], r["reason"]) for r in result["rows"]]


def by_id(result) -> dict[str, dict]:
    return {r["lead_id"]: r for r in result["rows"]}


def moment(value: str) -> datetime:
    return datetime.fromisoformat(value)


# ---------------------------------------------------------------------------
# The ranking rules, the groups and the order
# ---------------------------------------------------------------------------


def test_the_advisors_full_list_in_order(conn, cl):
    out = api(conn, cl, "pa_c1").call("call_list", p_all=True)
    assert set(out) == LIST_KEYS
    assert order(out) == ORDER
    assert [r["rank"] for r in out["rows"]] == list(range(1, len(ORDER) + 1))
    assert out["total"] == out["shown"] == len(ORDER) and out["cap"] == 12
    assert out["today"] == str(TODAY)
    for r in out["rows"]:
        assert set(r) == ROW_KEYS
        assert r["owner_person_id"] == cl["ids"]["pa_c1"]
    assert not set(OFF_LIST) & {r["lead_id"] for r in out["rows"]}
    # connected today (CL-X8) is counted; the removed lead (CL-X7) is not in anyone's scope
    assert out["called_today"] == 1


def test_facts_per_reason(conn, cl):
    rows = by_id(api(conn, cl, "pa_c1").call("call_list", p_all=True))
    assert rows["CL-P1"]["facts"] == {"what": "Send the fee breakup in writing", "due": str(day(2)),
                                      "made_by": "advisor", "days": 2}
    assert rows["CL-P2"]["facts"] == {"what": "decide on the batch", "due": str(day(1)), "made_by": "lead", "days": 1}
    assert rows["CL-P4"]["facts"] == {"what": "Send the sample schedule", "due": str(TODAY), "made_by": "advisor",
                                      "days": 0}
    assert rows["CL-C1"]["facts"] == {"on": str(day(7))}
    assert rows["CL-C6"]["facts"] == {"on": str(day(3))}
    assert rows["CL-C4"]["facts"] == {"on": str(TODAY)}
    assert rows["CL-S2"]["facts"] == {"on": str(day(7))}
    assert rows["CL-S1"]["facts"] == {}
    assert rows["CL-N1"]["facts"] == {"on": str(day(1))} and rows["CL-N3"]["facts"] == {}
    assert rows["CL-K2"]["facts"] == {"days": 14} and rows["CL-K5"]["facts"] == {"days": 4}
    k7 = rows["CL-K7"]["facts"]
    assert k7["days"] == 3 and moment(k7["tried_at"]) == at(0, 10)
    assert "tried_at" not in rows["CL-K1"]["facts"]
    assert rows["CL-K1"]["status_bucket"] == "int" and rows["CL-K1"]["persona_code"] == "P04"
    assert moment(rows["CL-K1"]["last_connected_at"]) == at(3)
    assert rows["CL-N1"]["last_connected_at"] is None


def test_a_long_promise_is_cut_at_a_word(conn, cl):
    long = ("Send the full written fee breakup with every instalment, the weekend batch dates, the plan for "
            "each month and the sample schedule")
    out = api(conn, cl, "pa_c1").call(
        "call_list", p_all=True, rollback=True,
        setup=[("update private.promise set what = %s where lead_id = 'CL-P1'", [long])])
    what = by_id(out)["CL-P1"]["facts"]["what"]
    assert len(what) <= 120 and what.endswith(chr(8230)) and long.startswith(what[:-1])


def test_a_holiday_moves_the_default_due_date(conn, cl):
    out = api(conn, cl, "pa_c1").call(
        "call_list", p_all=True, rollback=True,
        setup=[("update private.work_calendar set is_working_day = false where day = %s", [day(1)])])
    assert "CL-P4" not in by_id(out)  # due 3 Dec now, and quiet for 20 days


def test_a_promise_marked_not_needed_leaves_at_once(conn, cl):
    a = api(conn, cl, "pa_c1")
    out = a.call("call_list", p_all=True, rollback=True, setup=[(
        "insert into private.promise_mark (lead_id, promise_key, marked_by, mark) "
        "values ('CL-P3', 'k1', %s, 'not_needed')", [uid("pa_c1")])])
    assert "CL-P3" not in by_id(out)


def test_one_more_day_moves_leads_across_the_edges(conn, cl):
    """Tomorrow: the callback asked for 8 days ago and the discount ask 8 days ago no longer count
    (both leads are simply going cold now); the 15-day cold lead falls off; the 3-day cold lead comes
    in; the follow-up date and the default promise due date of tomorrow arrive."""
    tomorrow = datetime.combine(day(-1), time(12, 0), IST).isoformat()
    out = api(conn, cl, "pa_c1").call(
        "call_list", p_all=True, rollback=True,
        setup=[("update private.app_flag set value = %s where name = 'clock_override'", [Jsonb(tomorrow)])])
    rows = by_id(out)
    assert rows["CL-C1"]["reason"] == "cold" and rows["CL-S2"]["reason"] == "cold"
    assert "CL-K2" not in rows
    assert rows["CL-K3"]["reason"] == "cold" and rows["CL-K3"]["facts"]["days"] == 3
    assert rows["CL-C5"]["reason"] == "followup_date"
    assert rows["CL-P5"]["reason"] == "promise_mine_today"
    assert "CL-X8" not in rows  # connected yesterday: 1 day, not going cold yet
    assert "CL-K7" in rows and "tried_at" not in rows["CL-K7"]["facts"]


def test_the_cap_and_p_all(conn, cl):
    a = api(conn, cl, "pa_c1")
    capped = a.call("call_list")
    full = a.call("call_list", p_all=True)
    assert capped["shown"] == 12 and len(capped["rows"]) == 12 and capped["total"] == len(ORDER)
    assert order(capped) == ORDER[:12]
    assert full["rows"][:12] == capped["rows"]
    assert full["shown"] == len(ORDER)


# ---------------------------------------------------------------------------
# The "Called" tick
# ---------------------------------------------------------------------------


def test_a_tick_takes_the_lead_off_at_once_and_back_the_next_day(conn, cl):
    a = api(conn, cl, "pa_c1")
    marked = a.call("call_list_mark", p_lead_id="CL-K1", p_done=True)
    assert marked == {"ok": True, "lead_id": "CL-K1", "done": True, "day": str(TODAY), "called_today": 2}
    out = a.call("call_list", p_all=True)
    assert "CL-K1" not in by_id(out) and out["called_today"] == 2 and out["total"] == len(ORDER) - 1
    # ticking again changes nothing
    assert a.call("call_list_mark", p_lead_id="CL-K1", p_done=True)["called_today"] == 2
    # the next IST day it is back, because the rules still put it there
    tomorrow = datetime.combine(day(-1), time(9, 0), IST).isoformat()
    nxt = a.call("call_list", p_all=True, rollback=True,
                 setup=[("update private.app_flag set value = %s where name = 'clock_override'", [Jsonb(tomorrow)])])
    assert by_id(nxt)["CL-K1"]["facts"]["days"] == 4
    # taking the tick back returns it today
    assert a.call("call_list_mark", p_lead_id="CL-K1", p_done=False)["called_today"] == 1
    assert "CL-K1" in by_id(a.call("call_list", p_all=True))


def test_ticks_follow_the_users_email_not_the_stored_person_link(conn, cl):
    a = api(conn, cl, "pa_c1")
    a.call("call_list_mark", p_lead_id="CL-K1", p_done=True)
    out = a.call("call_list", p_all=True, rollback=True,
                 setup=[("update private.app_user set person_id = null where user_id = %s", [uid("pa_c1")])])
    assert "CL-K1" not in by_id(out) and out["called_today"] == 2


def test_a_manager_sees_the_advisors_ticks_and_their_own_do_not_change_that_list(conn, cl):
    a = api(conn, cl, "pa_c1")
    mgr = api(conn, cl, "mgr_c")
    pa = cl["ids"]["pa_c1"]
    a.call("call_list_mark", p_lead_id="CL-K1", p_done=True)
    seen = mgr.call("call_list", p_pa=pa, p_all=True)
    assert "CL-K1" not in by_id(seen) and seen["called_today"] == 2
    # the manager's own tick is the manager's: the advisor's list keeps the lead
    assert mgr.call("call_list_mark", p_lead_id="CL-K5", p_done=True)["called_today"] == 0
    assert "CL-K5" in by_id(a.call("call_list", p_all=True))
    assert "CL-K5" in by_id(mgr.call("call_list", p_pa=pa, p_all=True))


def test_mark_arguments_and_scope(conn, cl, as_user):
    a = api(conn, cl, "pa_c1")
    expect_error("invalid_argument", a.call, "call_list_mark", p_lead_id="bad id!", p_done=True)
    expect_error("invalid_argument", a.call, "call_list_mark", p_lead_id="CL-K1", p_done=None)
    expect_error("not_found", a.call, "call_list_mark", p_lead_id="CL-NONE", p_done=True)
    expect_error("not_found", a.call, "call_list_mark", p_lead_id="CL-X7", p_done=True)  # removed
    expect_error("not_found", as_user("pa_a1").call, "call_list_mark", p_lead_id="CL-K1", p_done=True)
    expect_error("not_found", api(conn, cl, "pa_c2").call, "call_list_mark", p_lead_id="CL-K1", p_done=True)


def test_mark_is_refused_in_maintenance(conn, cl):
    err = expect_error("maintenance", api(conn, cl, "pa_c1").call, "call_list_mark", rollback=True,
                       setup=[("update private.app_flag set value = 'true' where name = 'maintenance'", [])],
                       p_lead_id="CL-K1", p_done=True)
    assert err.sqlstate == "55000"


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


def test_who_may_open_whose_list(conn, cl, as_user, world):
    ids = cl["ids"]
    a = api(conn, cl, "pa_c1")
    assert order(a.call("call_list", p_pa=ids["pa_c1"], p_all=True)) == ORDER
    expect_error("not_found", a.call, "call_list", p_pa=ids["pa_c2"])
    mgr = api(conn, cl, "mgr_c")
    assert order(mgr.call("call_list", p_pa=ids["pa_c1"], p_all=True)) == ORDER
    assert [r["lead_id"] for r in mgr.call("call_list", p_pa=ids["pa_c2"])["rows"]] == ["CL-B1"]
    expect_error("not_found", mgr.call, "call_list", p_pa=world.person_ids["pa_a1"])
    expect_error("not_found", as_user("mgr_a").call, "call_list", p_pa=ids["pa_c1"])
    leader = as_user("leader")
    assert order(leader.call("call_list", p_pa=ids["pa_c1"], p_all=True)) == ORDER
    expect_error("not_found", leader.call, "call_list", p_pa=987654321)
    # without p_pa: the caller's own leads (a manager owns none here; leadership has no leads)
    assert mgr.call("call_list")["rows"] == [] and leader.call("call_list")["total"] == 0


def test_the_team_table(conn, cl, as_user):
    ids = cl["ids"]
    mgr = api(conn, cl, "mgr_c")
    team = mgr.call("call_list_team")
    assert set(team) == {"today", "pod", "totals", "rows"} and team["pod"] is None
    assert [r["person_id"] for r in team["rows"]] == [ids["pa_c1"], ids["pa_c2"]]
    first, second = team["rows"]
    assert set(first) == {"person_id", "name", "to_call", "overdue_promises", "buying_signals", "connected_today",
                          "called_today", "top"}
    assert first["name"] == "Fixture Advisor C1"
    assert (first["to_call"], first["overdue_promises"], first["buying_signals"]) == (len(ORDER), 3, 2)
    assert (first["connected_today"], first["called_today"]) == (1, 1)
    own = mgr.call("call_list", p_pa=ids["pa_c1"])
    assert first["to_call"] == own["total"]
    top = own["rows"][0]
    assert first["top"] == {"group": top["group"], "reason": top["reason"], "facts": top["facts"],
                            "status_bucket": top["status_bucket"]}
    assert second["to_call"] == 1 and second["top"]["reason"] == "cold"
    assert team["totals"] == {"to_call": len(ORDER) + 1, "overdue_promises": 3, "buying_signals": 2,
                              "connected_today": 1, "called_today": 1}
    # a tick counts as called today
    api(conn, cl, "pa_c2").call("call_list_mark", p_lead_id="CL-B1", p_done=True)
    again = mgr.call("call_list_team")
    assert again["rows"][1]["to_call"] == 0 and again["rows"][1]["top"] is None
    assert again["rows"][1]["called_today"] == 1 and again["totals"]["called_today"] == 2
    # an advisor sees their own row only
    assert [r["person_id"] for r in api(conn, cl, "pa_c1").call("call_list_team")["rows"]] == [ids["pa_c1"]]


def team_mode(cl, world, source: str) -> list[tuple[str, list]]:
    """Setup statements (rolled back with the call) for a team switch value. In pod mode advisor C1
    is in a pod led by manager A and advisor C2 in a pod led by manager C, and every lead is moved
    to its owner's team manager, as api.admin_apply_teams does."""
    if source == "hr":
        return [("update private.app_flag set value = '\"hr\"' where name = 'team_source'", [])]
    ids = cl["ids"]
    return [
        ("update private.app_flag set value = '\"pod\"' where name = 'team_source'", []),
        ("update private.person set mapped_pod = 'Pod Gamma', map_state = 'pa_name' where person_id = %s",
         [ids["pa_c1"]]),
        ("update private.person set mapped_pod = 'Pod Delta', map_state = 'pa_name' where person_id = %s",
         [ids["pa_c2"]]),
        ("insert into private.pod_leader (pod_key, pod, decision, leader_person_id, decided_by) values "
         "('pod gamma', 'Pod Gamma', 'leader', %s, 'test'), ('pod delta', 'Pod Delta', 'leader', %s, 'test')",
         [world.person_ids["mgr_a"], ids["mgr_c"]]),
        ("select private.apply_teams(null, 'test')", []),
    ]


@pytest.mark.parametrize("source", ["hr", "pod"])
def test_my_people_follow_the_team_switch(conn, cl, as_user, world, source):
    """A manager's people are the owners of the leads in their scope, the rule the filter options and
    the home breakdown use: in HR mode the HR reports, in pod mode the people of the pods they lead."""
    ids = cl["ids"]
    setup = team_mode(cl, world, source)
    mgr_c, mgr_a = api(conn, cl, "mgr_c"), as_user("mgr_a")

    def people(who):
        return [r["person_id"] for r in who.call("call_list_team", rollback=True, setup=setup)["rows"]]

    def options(who):
        return {p["person_id"] for p in who.call("lead_filter_options", rollback=True, setup=setup)["pas"]}

    if source == "hr":
        assert people(mgr_c) == [ids["pa_c1"], ids["pa_c2"]]
        assert ids["pa_c1"] not in people(mgr_a)
        expect_error("not_found", mgr_a.call, "call_list", rollback=True, setup=setup, p_pa=ids["pa_c1"])
    else:
        assert people(mgr_c) == [ids["pa_c2"]]
        assert ids["pa_c1"] in people(mgr_a) and ids["pa_c2"] not in people(mgr_a)
        expect_error("not_found", mgr_c.call, "call_list", rollback=True, setup=setup, p_pa=ids["pa_c1"])
        moved = mgr_a.call("call_list", rollback=True, setup=setup, p_pa=ids["pa_c1"], p_all=True)
        assert order(moved) == ORDER
    # the same people as the Leads page's advisor filter, in both modes
    assert set(people(mgr_c)) == options(mgr_c)
    assert set(people(mgr_a)) == options(mgr_a)
    # an advisor's own list does not depend on the switch
    assert order(api(conn, cl, "pa_c1").call("call_list", rollback=True, setup=setup, p_all=True)) == ORDER


def test_the_team_table_needs_a_pod_for_leadership_only(conn, cl, as_user):
    leader = as_user("leader")
    err = expect_error("invalid_argument", leader.call, "call_list_team")
    assert err.sqlstate == "22023"
    expect_error("invalid_argument", as_user("admin").call, "call_list_team", p_pod="")
    expect_error("invalid_argument", api(conn, cl, "mgr_c").call, "call_list_team", p_pod=POD)
    expect_error("invalid_argument", api(conn, cl, "pa_c1").call, "call_list_team", p_pod=POD)
    team = leader.call("call_list_team", p_pod=POD)
    assert team["pod"] == POD
    assert [r["person_id"] for r in team["rows"]] == [cl["ids"]["pa_c1"], cl["ids"]["pa_c2"]]
    assert leader.call("call_list_team", p_pod="Pod Nowhere")["rows"] == []


def test_a_lead_out_of_scope_is_not_found_in_the_brief(conn, cl, as_user):
    expect_error("not_found", as_user("pa_a1").call, "lead_brief", p_lead_id="CL-BR")
    expect_error("not_found", api(conn, cl, "pa_c2").call, "lead_brief", p_lead_id="CL-BR")
    expect_error("not_found", api(conn, cl, "pa_c1").call, "lead_brief", p_lead_id="CL-X7")
    expect_error("not_found", api(conn, cl, "pa_c1").call, "lead_brief", p_lead_id="CL-NONE")
    expect_error("invalid_argument", api(conn, cl, "pa_c1").call, "lead_brief", p_lead_id="bad id!")
    assert api(conn, cl, "mgr_c").call("lead_brief", p_lead_id="CL-BR")["lead_id"] == "CL-BR"


# ---------------------------------------------------------------------------
# Access log and the next refresh
# ---------------------------------------------------------------------------


def last_log(su, user_id):
    return su.execute("select action, lead_id, filters, rows_returned from private.access_log "
                      "where user_id = %s order by id desc limit 1", [user_id]).fetchone()


def test_one_access_log_row_per_call(conn, cl, su):
    ids = cl["ids"]
    a = api(conn, cl, "pa_c1")
    a.call("call_list")
    assert last_log(su, uid("pa_c1")) == ("list", None, {"fn": "call_list", "pa": ids["pa_c1"], "all": False}, 12)
    a.call("call_list_team")
    assert last_log(su, uid("pa_c1")) == ("list", None, {"fn": "call_list_team", "pod": None}, 1)
    a.call("lead_brief", p_lead_id="CL-BR")
    assert last_log(su, uid("pa_c1")) == ("open_lead", "CL-BR", {"view": "brief"}, 1)
    a.call("call_list_mark", p_lead_id="CL-K1", p_done=True)
    assert last_log(su, uid("pa_c1")) == ("list", "CL-K1", {"fn": "call_list_mark", "done": True}, 1)
    counts = dict(su.execute("select action, sum(n) from private.rate_counter where user_id = %s group by action",
                             [uid("pa_c1")]).fetchall())
    assert counts == {"list": 2, "open": 1, "mark": 1}


def test_next_refresh_follows_the_recorded_schedule(conn, cl):
    a = api(conn, cl, "pa_c1")
    clear = ("delete from private.sync_state where lane = 'facts' and source = 'schedule'", [])

    def with_times(times):
        put = ("insert into private.sync_state (lane, source, detail) values ('facts', 'schedule', %s)",
               [Jsonb({"facts_max_age_s": 14400, "times": times})])
        return a.call("call_list", rollback=True, setup=[clear, put])["next_refresh_at"]

    assert a.call("call_list", rollback=True, setup=[clear])["next_refresh_at"] is None
    assert moment(with_times(["08:00", "13:00", "20:00"])) == at(0, 13)  # the clock is 12:00 IST
    assert moment(with_times(["08:00", "11:00"])) == at(-1, 8)  # none left today: tomorrow's first
    assert with_times(["junk", 7]) is None


# ---------------------------------------------------------------------------
# The brief
# ---------------------------------------------------------------------------


def brief(conn, cl, setup=None):
    return api(conn, cl, "pa_c1").call("lead_brief", p_lead_id="CL-BR", rollback=True, setup=setup)


def test_the_brief_lines(conn, cl):
    out = brief(conn, cl)
    assert set(out) == BRIEF_KEYS
    assert (out["today"], out["lead_id"], out["persona_code"], out["persona_suggested"]) == (
        str(TODAY), "CL-BR", PERSONA, None)
    assert (out["status_bucket"], out["lead_status"], out["analysed"]) == ("ni", "Synthetic status ni", True)
    last = out["last_call"]
    assert moment(last["at"]) == at(5) and last["duration_ms"] == 20 * 60000
    assert last["summary"] == "Talked through fees and the weekend batch"  # the lead card's line first
    assert moment(last["summary_at"]) == at(5)
    assert out["promise"] == {"made_by": "advisor", "what": "send the fee breakup in writing", "due": str(day(2)),
                              "days_overdue": 2, "more": 1}
    # primary first, then the newest; never a long quote, an advisor's turn or an objection
    assert out["words"] == ["Four years in the same pay band.", "Weekends are the only time I have."]
    assert out["expect"] == {"theme": THEME, "label": "Fixture objection seven",
                             "quote": "The fee is too high for now.", "basis": "pushback"}
    assert out["worked"] == {"theme": THEME, "playbook": None, "summary": REPLY_OK, "counts": None}
    assert len(json.dumps(out)) < 2048


def test_last_call_fallbacks(conn, cl):
    # the latest connected call is not analysed: the summary of the call before, with its time
    out = brief(conn, cl, setup=[(
        "insert into private.call (call_id, lead_id, started_at, duration_ms, connected) "
        "values ('CL-BR-c3', 'CL-BR', %s, 60000, true)", [at(1)])])
    assert moment(out["last_call"]["at"]) == at(1) and out["last_call"]["duration_ms"] == 60000
    assert out["last_call"]["summary"] == "Talked through fees and the weekend batch"
    assert moment(out["last_call"]["summary_at"]) == at(5)
    # no line in the lead card: the call's own analysis summary
    out = brief(conn, cl, setup=[("delete from private.lead_insight where lead_id = 'CL-BR'", [])])
    assert out["last_call"]["summary"] == "Analysis summary two"
    # a long summary is cut at a word to 140 characters
    long = "Went through " + "the fee plan and the weekend batch " * 8
    out = brief(conn, cl, setup=[("update private.call_analysis set card = %s where call_id = 'CL-BR-c2'",
                                  [Jsonb({"summary": long})]),
                                 ("delete from private.lead_insight where lead_id = 'CL-BR'", [])])
    summary = out["last_call"]["summary"]
    assert len(summary) <= 140 and summary.endswith(chr(8230))
    # no summary anywhere: the call without one
    out = brief(conn, cl, setup=[("delete from private.lead_insight where lead_id = 'CL-BR'", []),
                                 ("delete from private.call_analysis where lead_id = 'CL-BR'", [])])
    assert out["last_call"]["summary"] is None and out["last_call"]["summary_at"] is None
    assert out["analysed"] is False


def test_a_lead_with_nothing_yet_falls_back_on_every_line(conn, cl):
    out = api(conn, cl, "pa_c1").call("lead_brief", p_lead_id="CL-N1")
    assert out["analysed"] is False and out["last_call"] is None and out["promise"] is None
    assert out["words"] == [] and out["expect"] is None
    assert out["worked"] == {"theme": None, "playbook": None, "summary": None, "counts": None}


def test_expect_falls_back_in_order(conn, cl):
    no_pushback = ("update private.objection_exchange set outcome = 'advanced' where lead_id = 'CL-BR'", [])
    out = brief(conn, cl, setup=[(
        "update private.objection_exchange set outcome = 'unanswered' where exchange_id = 'CL-BR-x2'", [])])
    assert out["expect"]["theme"] == THEME2 and out["expect"]["basis"] == "no_answer"
    assert out["expect"]["quote"] == "Will the batch suit me?" and out["expect"]["label"] == "Fixture objection eight"
    note = ("update private.lead_insight set not_enrolled = %s where lead_id = 'CL-BR'",
            [Jsonb({"side": "lead", "lead_reason": THEME2, "confidence": "medium"})])
    out = brief(conn, cl, setup=[no_pushback, note])
    assert out["expect"]["theme"] == THEME2 and out["expect"]["basis"] == "not_enrolled"
    low = ("update private.lead_insight set not_enrolled = %s where lead_id = 'CL-BR'",
           [Jsonb({"side": "lead", "lead_reason": THEME2, "confidence": "low"})])
    out = brief(conn, cl, setup=[no_pushback, low])
    # most raised: two objection items and one exchange on THEME against one exchange on THEME2
    assert out["expect"] == {"theme": THEME, "label": "Fixture objection seven",
                             "quote": "It is a big amount at one go.", "basis": "most_raised"}


def test_a_playbook_line_comes_first_and_the_summary_stays_under_it(conn, cl):
    snippet = ("insert into app.playbook_snippet (pid, trigger_kind, trigger_code, text, approved_by, approved_at, "
               "active) values (%s, 'objection', %s, 'Show the monthly plan beside the goal.', 'fixture', now(), "
               "true)", [PERSONA, THEME])
    out = brief(conn, cl, setup=[snippet])
    assert out["worked"] == {"theme": THEME, "playbook": "Show the monthly plan beside the goal.",
                             "summary": REPLY_OK, "counts": None}
    draft = ("insert into app.playbook_snippet (pid, trigger_kind, trigger_code, text, active) "
             "values (%s, 'objection', %s, 'A draft line', false)", [PERSONA, THEME])
    assert brief(conn, cl, setup=[draft])["worked"]["playbook"] is None


def test_flag_off_gives_counts_instead_of_a_summary(conn, cl):
    off = ("update private.app_flag set value = 'false' where name = 'brief_peer_replies'", [])
    out = brief(conn, cl, setup=[off])
    # 12 of the 32 enrolled peers raised the theme
    assert out["worked"] == {"theme": THEME, "playbook": None, "summary": None,
                             "counts": {"raised": 12, "enrolled": 32}}


def test_the_flag_is_seeded_on(su):
    assert su.execute("select value from private.app_flag where name = 'brief_peer_replies'").fetchone()[0] is True


def test_group_and_cell_minimums(conn, cl):
    fewer_enrolled = ("update private.lead set enrolled = false, stage = 'followup' where lead_id = any (%s)",
                      [PEERS[-3:]])
    out = brief(conn, cl, setup=[fewer_enrolled])  # 29 enrolled peers: no group anywhere
    assert out["worked"] == {"theme": THEME, "playbook": None, "summary": None, "counts": None}
    fewer_raised = ("delete from private.lead_item where lead_id = any (%s) and kind = 'objection'", [PEERS[9:12]])
    out = brief(conn, cl, setup=[fewer_raised])  # 9 raised the theme
    assert out["worked"] == {"theme": THEME, "playbook": None, "summary": None, "counts": None}
    out = brief(conn, cl, setup=[("delete from private.lead_item where lead_id = any (%s) and kind = 'objection'",
                                  [PEERS[10:12]])])  # 10 raised it: shown
    assert out["worked"]["summary"] == REPLY_OK


def test_the_summary_filters(conn, cl, su):
    ok = "select private.brief_summary_ok(%s)"
    for bad in ("Offered a 10 point waiver", "A 5% waiver", "Fee in rupees", "Rs. off the plan", "Two lakh plan",
                "A 2 crore team", "Priced in USD", chr(8377) + " plan", "Price in $", "Plan in " + chr(8364),
                "", "   ", None):
        assert su.execute(ok, [bad]).fetchone()[0] is not True, bad
    for good in ("Walked through the weekend plan", "Set yours and hers side by side", "Across the course"):
        assert su.execute(ok, [good]).fetchone()[0] is True, good
    # only advanced exchanges: with the clean one set to pushback, the older clean one is chosen
    out = brief(conn, cl, setup=[(
        "update private.objection_exchange set outcome = 'pushback' where exchange_id = %s", [f"{PEERS[4]}-x"])])
    assert out["worked"]["summary"] == "An older clean reply that is never chosen"


def test_only_a_theme_the_lead_raised_gets_a_summary(su, cl):
    with su.transaction(force_rollback=True):
        for peer in PEERS[:12]:
            su.execute("insert into private.lead_item (item_id, lead_id, kind, category, quote, method) "
                       "values (%s, %s, 'objection', 'OBJ_C09', 'Peer quote nine', 'fixture')", [f"{peer}-o9", peer])
        su.execute("update private.objection_exchange set objection_theme = 'OBJ_C09' where exchange_id = %s",
                   [f"{PEERS[4]}-x"])
        reply = ("select private.brief_peer_reply('CL-BR', 'OBJ_C09', "
                 "(select g.peers from private.brief_group('CL-BR', 30) as g))")
        assert su.execute(reply).fetchone()[0] is None
        su.execute("insert into private.lead_item (item_id, lead_id, kind, category, quote, method) "
                   "values ('CL-BR-o9', 'CL-BR', 'objection', 'OBJ_C09', 'My own words', 'fixture')")
        assert su.execute(reply).fetchone()[0] == REPLY_OK


@pytest.mark.parametrize("p_min", [1, 2, 30])
def test_the_group_is_the_chats_group(su, cl, world, p_min):
    """private.brief_group's one pass gives the basis and the peers private.chat_basis and
    private.chat_peer_ids give, for every lead of the fixture and of this module."""
    leads = [r[0] for r in su.execute("select lead_id from private.lead order by lead_id").fetchall()]
    with su.transaction(force_rollback=True):
        # a provisional lead (suggested persona), an erased peer, a prior customer, blank band
        su.execute("update private.lead_persona set persona_code = 'PROV', persona_suggested = %s "
                   "where lead_id = 'CL-PEER-31'", [PERSONA])
        su.execute("insert into private.erasure_suppression (lead_id, requested_by) values ('CL-PEER-30', 'test')")
        su.execute("update private.lead set prior_customer = true where lead_id = 'CL-PEER-29'")
        su.execute("update private.lead set experience_band = '  ' where lead_id = 'T-A1-002'")
        for lead_id in leads:
            basis = su.execute("select private.chat_basis(%s, %s)", [lead_id, p_min]).fetchone()[0]
            kind, peers, persona_peers = su.execute(
                "select g.kind, g.peers, g.persona_peers from private.brief_group(%s, %s) as g",
                [lead_id, p_min]).fetchone()
            if basis is None:
                assert kind is None and peers is None, lead_id
            else:
                expected = su.execute("select private.chat_peer_ids(%s, %s, true)",
                                      [lead_id, Jsonb(basis)]).fetchone()[0]
                assert (kind, peers) == (basis["kind"], expected), lead_id
            pc = su.execute(
                "select case when persona_code ~ '^P[0-9]{2}$' then persona_code when persona_code = 'PROV' "
                "then persona_suggested end from private.lead_persona where lead_id = %s", [lead_id]).fetchone()
            if pc and pc[0]:
                alone = su.execute("select private.chat_peer_ids(%s, %s, true)",
                                   [lead_id, Jsonb({"persona_code": pc[0]})]).fetchone()[0]
                assert persona_peers == alone, lead_id
            else:
                assert persona_peers is None, lead_id


def test_nothing_of_another_lead_but_the_one_summary(conn, cl):
    out = brief(conn, cl)
    text = json.dumps(out)
    assert REPLY_OK in text
    for other in ("CL-PEER", "Peer quote", "Peer advisor turn", "2026-08", "Own advisor turn", "Own reply summary",
                  *[reply for _o, reply in PEER_REPLIES if reply != REPLY_OK]):
        assert other not in text, other
    # with the counts instead, still nothing of a peer
    off = ("update private.app_flag set value = 'false' where name = 'brief_peer_replies'", [])
    text = json.dumps(brief(conn, cl, setup=[off]))
    assert "CL-PEER" not in text and "Peer" not in text and REPLY_OK not in text


# ---------------------------------------------------------------------------
# The trigger that keeps the newest call's signal
# ---------------------------------------------------------------------------


def signal(su, lead_id):
    return su.execute("select last_call_id, callback_on, discount_ask from private.lead_signal where lead_id = %s",
                      [lead_id]).fetchone()


def test_the_trigger_keeps_the_newest_call(su, cl):
    with su.transaction(force_rollback=True):
        add_call(su, "CL-N2", "CL-T-1", at(6), card={"next_step": {"callback_on": str(day(2))},
                                                     "price": {"discount_asks": [{"quote": "q"}]}})
        assert signal(su, "CL-N2") == ("CL-T-1", day(2), True)
        add_call(su, "CL-N2", "CL-T-2", at(4), card={"summary": "no keys"})  # newer call, no keys
        assert signal(su, "CL-N2") == ("CL-T-2", None, False)
        # re-analysing the older call never overwrites the newer one
        su.execute("insert into private.call_analysis (call_id, version, lead_id, card) values "
                   "('CL-T-1', 2, 'CL-N2', %s)", [Jsonb({"price": {"discount_asks": [{"quote": "q"}]}})])
        assert signal(su, "CL-N2") == ("CL-T-2", None, False)
        # a new analysis of the newest call replaces it (update too)
        su.execute("update private.call_analysis set card = %s where call_id = 'CL-T-2'",
                   [Jsonb({"next_step": {"callback_on": str(day(1))}})])
        assert signal(su, "CL-N2") == ("CL-T-2", day(1), False)
        # odd shapes give null and false, never an error
        for card in ({"next_step": "soon", "price": None}, {"next_step": {"callback_on": "2026-02-30"}},
                     {"next_step": {"callback_on": 20261201}, "price": {"discount_asks": "yes"}},
                     {"next_step": None, "price": {"discount_asks": []}}):
            su.execute("update private.call_analysis set card = %s where call_id = 'CL-T-2'", [Jsonb(card)])
            assert signal(su, "CL-N2") == ("CL-T-2", None, False), card


def test_the_one_time_fill_matches_the_trigger(su, cl):
    fill = UP.read_text(encoding="utf-8").split("insert into private.lead_signal (lead_id, last_call_id",
                                                1)[1].split(";", 1)[0]
    rows = su.execute("select" + fill.split("select", 1)[1]).fetchall()
    stored = su.execute("select lead_id, last_call_id, last_call_at, callback_on, discount_ask, analysed_at "
                        "from private.lead_signal").fetchall()
    assert sorted(rows) == sorted(stored) and len(stored) > 10


# ---------------------------------------------------------------------------
# The nightly prune, the catalog and the down file
# ---------------------------------------------------------------------------


def worker(su, statement):
    with su.transaction():
        su.execute("set local role hub_worker")
        value = su.execute(statement).fetchone()[0]
        su.execute("reset role")
        return value


def test_prune_keeps_seven_days(su, cl):
    with su.transaction(force_rollback=True):
        for n in (8, 7, 0):
            su.execute("insert into private.call_list_done (user_id, lead_id, day) values (%s, 'CL-K1', %s)",
                       [uid("pa_c1"), day(n)])
        assert worker(su, "select worker.prune_call_list()") == {"call_list_done": 1}
        left = [r[0] for r in su.execute("select day from private.call_list_done order by day").fetchall()]
        assert left == [day(7), day(0)]


def test_prune_is_for_the_worker_only(conn, cl):
    with pytest.raises(ApiError) as info:
        api(conn, cl, "pa_c1").query("select worker.prune_call_list()")
    assert info.value.sqlstate == "42501"


def test_new_tables_are_closed(su):
    for table in ("lead_signal", "call_list_done"):
        assert su.execute("select relrowsecurity from pg_class where oid = %s::regclass",
                          [f"private.{table}"]).fetchone()[0]
        for role in ("anon", "authenticated", "service_role", "hub_worker"):
            assert not su.execute("select has_table_privilege(%s, %s, 'select')",
                                  [role, f"private.{table}"]).fetchone()[0]


def test_the_down_file_undoes_only_this_migration_and_the_up_file_restores_it(su, cl):
    def shape():
        return (
            su.execute("select count(*) from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
                       "where n.nspname in ('api', 'private', 'worker')").fetchone()[0],
            su.execute("select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                       "where n.nspname = 'private' and c.relkind = 'r'").fetchone()[0],
            su.execute("select count(*) from pg_trigger where not tgisinternal").fetchone()[0],
        )

    with su.transaction(force_rollback=True):
        before = shape()
        su.execute(DOWN.read_text(encoding="utf-8"))
        assert su.execute("select to_regclass('private.lead_signal'), to_regclass('private.call_list_done')"
                          ).fetchone() == (None, None)
        assert su.execute("select count(*) from pg_proc where proname in ('call_list', 'call_list_team', "
                          "'lead_brief', 'call_list_mark', 'prune_call_list', 'call_list_rows')").fetchone()[0] == 0
        assert su.execute("select count(*) from private.app_flag where name = 'brief_peer_replies'"
                          ).fetchone()[0] == 0
        after_down = shape()
        assert after_down[0] == before[0] - 17 and after_down[1] == before[1] - 2 and after_down[2] == before[2] - 1
        # the analyses stay, and a new one writes no signal
        add_call(su, "CL-N2", "CL-T-9", at(1), card={"summary": "after down"})
        su.execute(UP.read_text(encoding="utf-8"))
        assert shape() == before
        assert signal(su, "CL-N2") == ("CL-T-9", None, False)  # the one-time fill picked it up
        assert su.execute("select value from private.app_flag where name = 'brief_peer_replies'").fetchone()[0] is True
