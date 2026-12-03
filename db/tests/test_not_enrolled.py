"""Why a lead has not enrolled (migration 20261207001300_not_enrolled): the advisor_factor table
and the note on lead_insight, what private.not_enrolled_note assembles for api.open_lead in each
state and scope, that advisor factors never reach any list of what the lead said, who may run or
read what, and what the down file does to rows that already carry the new data. Every row here is
invented."""

from __future__ import annotations

import os
from datetime import datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

import pgtest
from helpers import IST, ROOT, ApiError

LOST = "T-A1-003"  # pa_a1's lead in the Not interested bucket; one stated objection OBJ_C01 on call 1
OPEN = "T-A1-001"  # pa_a1's lead in the follow-up bucket
ENROLLED = "T-S-001"  # pa_solo's lead, enrolled in the fixture world
DAY1 = datetime(2026, 11, 3, 10, 0, tzinfo=IST)
DAY2 = DAY1 + timedelta(days=2)
API_ROLES = ("anon", "authenticated", "service_role")
MIGRATION = "20261207001300_not_enrolled.sql"
LABEL = ("insert into app.taxonomy_label (code, kind, label) values (%s, 'advisor_factor', %s)", ["ADV_C01",
         "Fixture advisor factor one"])  # fmt: skip

FACTOR = """insert into private.advisor_factor (factor_id, lead_id, call_id, call_started_at, category, what,
                quote, quote_speaker, minute, is_primary)
            values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""


def factor(factor_id, category="ADV_C01", *, lead=LOST, call=1, at=DAY1, speaker="advisor", minute=3.0,
           primary=False, quote=None):  # fmt: skip
    params = [factor_id, lead, f"C-{lead}-{call}", at, category, f"Synthetic factor {factor_id}",
              quote or f"Synthetic advisor line {factor_id}", speaker, minute, primary]  # fmt: skip
    return FACTOR, params


def note(lead=LOST, *, side="both", lead_reason="OBJ_C01", advisor_reason="ADV_C01", stale=False, call=2):
    value = {
        "side": side,
        "lead_reason": lead_reason,
        "advisor_reason": advisor_reason,
        "reasoning": "Synthetic reasoning about the fee and an unanswered question.",
        "confidence": "medium",
        "as_of_call_id": f"C-{lead}-{call}",
        "as_of_call_at": DAY2.isoformat(),
        "written_at": "2026-11-06T10:00:00+05:30",
        "model": "fixture-model",
        "prompt_version": "v6.2@fixture",
        "stale": stale,
    }
    return "update private.lead_insight set not_enrolled = %s where lead_id = %s", [Jsonb(value), lead]


def page(as_user, key, lead, *setup):
    return as_user(key).call("open_lead", rollback=True, setup=list(setup), p_lead_id=lead)


# ---------------------------------------------------------------------------
# api.open_lead: each state
# ---------------------------------------------------------------------------


def test_a_lost_lead_with_a_note_shows_both_sides_with_labels_and_evidence(as_user):
    p = page(as_user, "pa_a1", LOST, LABEL, factor("f1", primary=True), factor("f2", call=2, at=DAY2), note())
    n = p["not_enrolled"]
    assert n["state"] == "lost"
    a = n["assessment"]
    assert (a["side"], a["confidence"], a["stale"]) == ("both", "medium", False)
    assert a["lead_reason"] == {"code": "OBJ_C01", "label": "Fixture objection one"}
    assert a["advisor_reason"] == {"code": "ADV_C01", "label": "Fixture advisor factor one"}
    assert a["reasoning"].startswith("Synthetic reasoning")
    assert (a["call_id"], a["call_no"], a["model"]) == (f"C-{LOST}-2", 2, "fixture-model")
    assert a["written_at"] == "2026-11-06T10:00:00+05:30"
    (lead_ev,) = a["evidence"]["lead"]
    assert (lead_ev["item_id"], lead_ev["speaker"], lead_ev["call_no"]) == (f"{LOST}-o1", "lead", 1)
    assert lead_ev["quote"] == "Synthetic objection about the fee commonword"
    # newest call first
    assert [e["factor_id"] for e in a["evidence"]["advisor"]] == ["f2", "f1"]
    assert set(a["evidence"]["advisor"][0]) == {"factor_id", "call_id", "call_no", "call_started_at", "minute",
                                                "speaker", "what", "quote"}  # fmt: skip
    assert [f["factor_id"] for f in n["advisor_factors"]] == ["f2", "f1"]
    assert n["advisor_factors"][1]["label"] == "Fixture advisor factor one"
    assert n["advisor_factors"][1]["is_primary"] is True


def test_an_open_lead_is_open_and_a_lead_without_a_note_has_no_assessment(as_user):
    p = page(as_user, "pa_a1", OPEN, factor("f1", lead=OPEN))
    assert p["not_enrolled"]["state"] == "open"
    assert p["not_enrolled"]["assessment"] is None
    assert [f["factor_id"] for f in p["not_enrolled"]["advisor_factors"]] == ["f1"]
    plain = page(as_user, "pa_a1", OPEN)
    assert plain["not_enrolled"] == {"state": "open", "assessment": None, "advisor_factors": []}


def test_an_enrolled_lead_shows_nothing_about_not_enrolling(as_user):
    assert page(as_user, "pa_solo", ENROLLED, factor("f1", lead=ENROLLED), note(ENROLLED))["not_enrolled"] is None
    by_stage = page(as_user, "pa_a1", OPEN, ("update private.lead set stage = 'enrolled' where lead_id = %s", [OPEN]),
                    note(OPEN))  # fmt: skip
    assert by_stage["not_enrolled"] is None


def test_unclear_and_none_reasons(as_user):
    unclear = page(as_user, "pa_a1", LOST, note(side="unclear", lead_reason=None, advisor_reason=None))
    a = unclear["not_enrolled"]["assessment"]
    assert (a["side"], a["lead_reason"], a["advisor_reason"]) == ("unclear", None, None)
    assert a["evidence"] == {"lead": [], "advisor": []}
    # "none": a reason that fits no category; its evidence is the uncoded rows of that side
    uncoded = page(as_user, "pa_a1", LOST, factor("f1", None), factor("f2"),
                   note(side="advisor", lead_reason=None, advisor_reason="none"))  # fmt: skip
    a = uncoded["not_enrolled"]["assessment"]
    assert a["advisor_reason"] == {"code": "none", "label": None}
    assert [e["factor_id"] for e in a["evidence"]["advisor"]] == ["f1"]


def test_a_stale_note_says_so_and_evidence_caps_at_five_newest_first(as_user):
    rows = [factor(f"f{n}", at=DAY1 + timedelta(hours=n)) for n in range(7)]
    p = page(as_user, "pa_a1", LOST, *rows, note(side="advisor", lead_reason=None, stale=True))
    a = p["not_enrolled"]["assessment"]
    assert a["stale"] is True
    assert [e["factor_id"] for e in a["evidence"]["advisor"]] == ["f6", "f5", "f4", "f3", "f2"]
    assert len(p["not_enrolled"]["advisor_factors"]) == 7


def test_the_lead_evidence_carries_the_stored_outcome_of_the_reply(as_user):
    outcome = ("update private.lead_item set detail = '{\"outcome\": \"pushback\"}' where item_id = %s",
               [f"{LOST}-o1"])  # fmt: skip
    a = page(as_user, "pa_a1", LOST, outcome, note())["not_enrolled"]["assessment"]
    assert a["evidence"]["lead"][0]["outcome"] == "pushback"


# ---------------------------------------------------------------------------
# api.open_lead: scope is the lead's own
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["pa_a1", "mgr_a", "leader"])
def test_whoever_may_open_the_lead_sees_the_advisor_side(as_user, key):
    p = page(as_user, key, LOST, factor("f1"), note())
    assert p["not_enrolled"]["assessment"]["advisor_reason"]["code"] == "ADV_C01"
    assert [f["factor_id"] for f in p["not_enrolled"]["advisor_factors"]] == ["f1"]


@pytest.mark.parametrize("key", ["pa_a2", "mgr_b"])
def test_nobody_else_gets_the_lead_at_all(as_user, key):
    with pytest.raises(ApiError) as info:
        page(as_user, key, LOST, factor("f1"), note())
    assert info.value.sqlstate == "P0002"


def test_the_only_change_to_open_lead_is_the_new_key(as_user):
    with_note = page(as_user, "pa_a1", LOST, factor("f1", quote="Synthetic advisor line zebraword"), note())
    plain = page(as_user, "pa_a1", LOST)
    assert {k: v for k, v in with_note.items() if k != "not_enrolled"} == {
        k: v for k, v in plain.items() if k != "not_enrolled"
    }
    up = (ROOT / "supabase/migrations" / MIGRATION).read_text(encoding="utf-8")
    gap = (ROOT / "supabase/migrations/20261206001200_gap_assessed.sql").read_text(encoding="utf-8")

    def body(text: str) -> str:
        start = text.index("create or replace function api.open_lead(p_lead_id text)")
        return text[start : text.index("$$;", start)]

    added = """,
    -- 20261207001300: why the lead has not enrolled (null for an enrolled lead)
    'not_enrolled', private.not_enrolled_note(v_lead.lead_id))"""
    assert body(up) == body(gap).replace("private.gap_agreement(v_lead.lead_id))",
                                         "private.gap_agreement(v_lead.lead_id)" + added)  # fmt: skip


# ---------------------------------------------------------------------------
# advisor factors never reach what the lead said
# ---------------------------------------------------------------------------


def test_no_other_reader_returns_advisor_factors_or_the_note(as_user):
    setup = [LABEL, factor("f1", quote="Synthetic advisor line zebraword"), note()]
    pa = as_user("pa_a1")
    for fn, kwargs in (
        ("search_leads", {"p_q": "zebraword"}),
        ("search_leads", {"p_q": "Synthetic reasoning"}),
        ("call_card", {"p_call_id": f"C-{LOST}-1"}),
        ("persona_page", {"p_pid": "P01"}),
        ("list_leads", {}),
        ("home_breakdown", {}),
        ("lead_activity", {"p_lead_id": LOST}),
    ):
        with_rows = pa.call(fn, rollback=True, setup=setup, **kwargs)
        without = pa.call(fn, rollback=True, **kwargs)
        assert with_rows == without, fn
    found = pa.call("search_leads", rollback=True, setup=setup, p_q="zebraword")
    assert found["rows"] == []


def test_the_table_and_the_column_have_their_checks(su):
    with su.transaction(force_rollback=True):
        su.execute(*factor("ok"))
        for bad in (factor("x1", "OBJ_C01"), factor("x2", speaker="someone")):
            with pytest.raises(psycopg.errors.CheckViolation):
                with su.transaction():
                    su.execute(*bad)
        for bad in (note(side="maybe"), note(advisor_reason="OBJ_C01"), note(lead_reason="lower")):
            with pytest.raises(psycopg.errors.CheckViolation, match="lead_insight_not_enrolled_shape"):
                with su.transaction():
                    su.execute(*bad)
        su.execute(*note(lead_reason="none", advisor_reason=None, side="lead"))


def test_labels_take_the_advisor_factor_kind(su):
    with su.transaction(force_rollback=True):
        su.execute(*LABEL)
        with pytest.raises(psycopg.errors.CheckViolation):
            su.execute("insert into app.taxonomy_label (code, kind, label) values ('ADV_C02', 'advisor', 'x')")


# ---------------------------------------------------------------------------
# privileges
# ---------------------------------------------------------------------------


def test_the_note_function_is_closed_to_the_api_roles_and_the_worker(su):
    oid = su.execute("select 'private.not_enrolled_note(text)'::regprocedure::oid").fetchone()[0]
    owner, secdef, config = su.execute(
        "select pg_get_userbyid(proowner), prosecdef, proconfig from pg_proc where oid = %s", [oid]
    ).fetchone()
    assert (owner, secdef, config) == ("hub_api", False, ['search_path=""'])
    public = su.execute(
        "select count(*) from aclexplode((select proacl from pg_proc where oid = %s)) a where a.grantee = 0", [oid]
    ).fetchone()[0]
    assert public == 0
    for role in (*API_ROLES, "hub_worker"):
        assert not su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0], role


@pytest.mark.parametrize("key", [None, "pa_a1", "admin"])
def test_no_web_role_reads_the_table_or_runs_the_function(as_user, key):
    for statement in ("select private.not_enrolled_note('T-A1-003')", "select * from private.advisor_factor",
                      "select not_enrolled from private.lead_insight"):  # fmt: skip
        with pytest.raises(ApiError) as info:
            as_user(key).query(statement)
        assert info.value.sqlstate == "42501"


def test_only_the_worker_reaches_the_factors_through_its_view(su):
    for privilege in ("select", "insert", "update", "delete"):
        assert su.execute(
            "select has_table_privilege('hub_worker', 'worker.advisor_factor', %s)", [privilege]
        ).fetchone()[0]
        for role in API_ROLES:
            for relation in ("worker.advisor_factor", "private.advisor_factor"):
                assert not su.execute(
                    "select has_table_privilege(%s, %s, %s)", [role, relation, privilege]
                ).fetchone()[0], (role, relation, privilege)
    assert not su.execute("select has_table_privilege('hub_worker', 'private.advisor_factor', 'select')").fetchone()[0]
    # the recreated view still carries the worker's grants, and the new column
    assert su.execute("select has_column_privilege('hub_worker', 'worker.lead_insight', 'not_enrolled', 'update')"
                      ).fetchone()[0]  # fmt: skip


# ---------------------------------------------------------------------------
# the down file
# ---------------------------------------------------------------------------


def test_the_down_file_deletes_factors_and_notes_and_keeps_the_rest_of_the_row(server):
    name = f"hub_test_{os.getpid()}_notenrolleddown"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        pgtest.migrate_up(url)
        with psycopg.connect(url, autocommit=True) as su:
            su.execute("insert into private.lead (lead_id, status_bucket, stage) values ('T-NE-1', 'ni', 'lost')")
            su.execute("insert into private.lead_insight (lead_id, card) values ('T-NE-1', '{\"summary\": \"kept\"}')")
            su.execute(*factor("f1", lead="T-NE-1"))
            su.execute(*note("T-NE-1"))
            su.execute(*LABEL)
        pgtest.apply_files(url, [pgtest.MIGRATIONS_DOWN_DIR / MIGRATION])
        with psycopg.connect(url, autocommit=True) as su:
            assert su.execute("select to_regclass('private.advisor_factor')").fetchone()[0] is None
            assert su.execute("select to_regclass('worker.advisor_factor')").fetchone()[0] is None
            assert su.execute("select to_regprocedure('private.not_enrolled_note(text)')").fetchone()[0] is None
            assert su.execute("select card from private.lead_insight where lead_id = 'T-NE-1'").fetchone()[0] == {
                "summary": "kept"
            }
            assert su.execute(
                "select count(*) from pg_attribute where attrelid = 'private.lead_insight'::regclass "
                "and attname = 'not_enrolled' and not attisdropped"
            ).fetchone()[0] == 0
            assert su.execute("select count(*) from app.taxonomy_label where code = 'ADV_C01'").fetchone()[0] == 0
            assert su.execute(
                "select has_table_privilege('hub_worker', 'worker.lead_insight', 'update')"
            ).fetchone()[0]
            with pytest.raises(psycopg.errors.CheckViolation):
                su.execute(*LABEL)
        pgtest.apply_files(url, [pgtest.MIGRATIONS_DIR / MIGRATION])  # and up again
        with psycopg.connect(url, autocommit=True) as su:
            su.execute(*factor("f1", lead="T-NE-1"))
            su.execute(*note("T-NE-1"))
            n = su.execute("select private.not_enrolled_note('T-NE-1')").fetchone()[0]
            assert n["state"] == "lost" and n["assessment"]["side"] == "both"
    finally:
        pgtest.drop_database(server, name)
