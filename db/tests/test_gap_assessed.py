"""Skill gaps the model assessed, set against the gaps the advisor named (migration
20261206001200_gap_assessed): the new lead_item source, the comparison private.gap_agreement
decides for every reader, api.open_lead's `skill_gaps`, who may run the function, and what the
down file does to rows that already carry the new source. Every row here is invented."""

from __future__ import annotations

import os
from datetime import datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

import pgtest
from helpers import IST, ApiError

LEAD = "T-A1-003"  # owned by pa_a1; no gap items in the fixture world
DAY1 = datetime(2026, 11, 3, 10, 0, tzinfo=IST)
DAY2 = DAY1 + timedelta(days=2)
DAY3 = DAY1 + timedelta(days=5)
API_ROLES = ("anon", "authenticated", "service_role")
MIGRATION = "20261206001200_gap_assessed.sql"

INSERT = """insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind, category, quote,
                minute, is_primary, method, what, source, detail)
            values (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'fixture', %s, %s, %s)"""


def gap(item_id, category, side, *, at=DAY1, minute=1.0, primary=False, kind="gap", lead=LEAD):
    """One item row as (statement, params). `side` names how the worker or the importer stores it:
    said (self_stated, a stated row), assessed (ai_assessed), advisor (advisor_diagnosed quoted in an
    advisor's turn, as the live worker stores it), advisor_imported (advisor_diagnosed on a stated
    row, as the earlier import stores it), said_no_source (an imported gap without a source),
    said_in_advisor_turn (self_stated, but the quote lies in an advisor's turn)."""
    source, detail = {
        "said": ("stated", {"gap_source": "self_stated", "speaker": "lead"}),
        "assessed": ("ai_assessed", {"gap_source": "ai_assessed", "confidence": "high", "speaker": "lead"}),
        "advisor": ("advisor_turn", {"gap_source": "advisor_diagnosed", "speaker": "advisor"}),
        "advisor_imported": ("stated", {"gap_source": "advisor_diagnosed"}),
        "said_no_source": ("stated", {}),
        "said_in_advisor_turn": ("advisor_turn", {"gap_source": "self_stated", "speaker": "advisor"}),
    }[side]
    call_id = f"C-{lead}-{at.day}"
    params = [item_id, lead, call_id, at, kind, category, f"Synthetic quote {item_id}", minute, primary,
              f"Synthetic gap {item_id}", source, Jsonb(detail)]
    return INSERT, params


def agreement(su, *rows, lead=LEAD) -> dict:
    with su.transaction(force_rollback=True):
        for statement, params in rows:
            su.execute(statement, params)
        return su.execute("select private.gap_agreement(%s)", [lead]).fetchone()[0]


def shown(result: dict) -> list[tuple]:
    """(status, category, item id shown, lead-side item id beside it) per entry, in order."""
    return [
        (g["status"], g["category"], g["item"]["item_id"], (g["lead_item"] or {}).get("item_id"))
        for g in result["gaps"]
    ]


# ---------------------------------------------------------------------------
# the stored source
# ---------------------------------------------------------------------------


def test_the_source_takes_ai_assessed_for_skill_gaps_only(su):
    with su.transaction(force_rollback=True):
        su.execute(*gap("g-ok", "GAP_C01", "assessed"))
        assert su.execute("select source from private.lead_item where item_id = 'g-ok'").fetchone()[0] == (
            "ai_assessed"
        )
    with pytest.raises(psycopg.errors.CheckViolation, match="lead_item_ai_assessed_is_gap"):
        with su.transaction(force_rollback=True):
            su.execute(*gap("g-pain", "PAIN_C01", "assessed", kind="pain"))
    with pytest.raises(psycopg.errors.CheckViolation, match="lead_item_source_check"):
        with su.transaction(force_rollback=True):
            statement, params = gap("g-odd", "GAP_C01", "said")
            params[10] = "model_guess"
            su.execute(statement, params)


# ---------------------------------------------------------------------------
# the comparison: each agreement value
# ---------------------------------------------------------------------------


def test_no_gaps_is_none(su):
    assert agreement(su) == {"agreement": "none", "lead_gaps": 0, "advisor_gaps": 0, "gaps": []}


def test_only_the_lead_side_is_ai_only_whether_said_or_assessed(su):
    r = agreement(su, gap("g1", "GAP_C01", "said"), gap("g2", "GAP_C02", "assessed"))
    assert (r["agreement"], r["lead_gaps"], r["advisor_gaps"]) == ("ai_only", 2, 0)
    assert shown(r) == [("ai_only", "GAP_C01", "g1", None), ("ai_only", "GAP_C02", "g2", None)]
    assert [g["item"]["source"] for g in r["gaps"]] == ["self_stated", "ai_assessed"]


def test_only_the_advisor_side_is_advisor_only(su):
    r = agreement(su, gap("a1", "GAP_C01", "advisor"))
    assert (r["agreement"], r["lead_gaps"], r["advisor_gaps"]) == ("advisor_only", 0, 1)
    assert shown(r) == [("advisor_only", "GAP_C01", "a1", None)]
    assert r["gaps"][0]["item"]["source"] == "advisor_diagnosed"


def test_a_shared_category_is_a_match_showing_the_advisors_gap_with_the_lead_side_beside_it(su):
    r = agreement(
        su,
        gap("g1", "GAP_C01", "assessed"),
        gap("a1", "GAP_C01", "advisor", minute=3.0),
        gap("g2", "GAP_C02", "said"),
        gap("a2", "GAP_C03", "advisor"),
    )
    assert r["agreement"] == "match"
    assert shown(r) == [
        ("match", "GAP_C01", "a1", "g1"),
        ("ai_only", "GAP_C02", "g2", None),
        ("advisor_only", "GAP_C03", "a2", None),
    ]
    first = r["gaps"][0]
    assert first["item"]["source"] == "advisor_diagnosed" and first["lead_item"]["source"] == "ai_assessed"
    assert first["item"]["quote"] == "Synthetic quote a1" and first["lead_item"]["quote"] == "Synthetic quote g1"
    assert set(first["item"]) == {"item_id", "source", "call_id", "call_started_at", "minute", "category",
                                  "what", "quote", "is_primary"}


def test_both_sides_without_a_shared_category_do_not_match_and_both_are_listed(su):
    r = agreement(su, gap("g1", "GAP_C01", "assessed"), gap("g2", "GAP_C02", "said"), gap("a1", "GAP_C03", "advisor"))
    assert (r["agreement"], r["lead_gaps"], r["advisor_gaps"]) == ("does_not_match", 2, 1)
    assert shown(r) == [
        ("ai_only", "GAP_C01", "g1", None),
        ("ai_only", "GAP_C02", "g2", None),
        ("advisor_only", "GAP_C03", "a1", None),
    ]


# ---------------------------------------------------------------------------
# no category, ties, several calls
# ---------------------------------------------------------------------------


def test_a_gap_without_a_category_never_matches_and_stands_on_its_own(su):
    r = agreement(
        su,
        gap("g1", None, "said"),
        gap("g2", None, "assessed", at=DAY2),
        gap("a1", None, "advisor"),
    )
    assert r["agreement"] == "does_not_match"
    assert shown(r) == [
        ("ai_only", None, "g2", None),  # uncoded entries: newest call first
        ("ai_only", None, "g1", None),
        ("advisor_only", None, "a1", None),
    ]
    with_code = agreement(su, gap("g1", None, "said"), gap("g3", "GAP_C01", "said"), gap("a1", "GAP_C01", "advisor"))
    assert with_code["agreement"] == "match"
    assert shown(with_code) == [("match", "GAP_C01", "a1", "g3"), ("ai_only", None, "g1", None)]


def test_the_newest_call_wins_within_a_category_on_each_side(su):
    r = agreement(
        su,
        gap("g-old", "GAP_C01", "said", at=DAY1),
        gap("g-new", "GAP_C01", "assessed", at=DAY3),
        gap("a-old", "GAP_C01", "advisor", at=DAY2),
        gap("a-new", "GAP_C01", "advisor", at=DAY3, minute=9.0),
    )
    assert (r["agreement"], r["lead_gaps"], r["advisor_gaps"]) == ("match", 2, 2)
    assert shown(r) == [("match", "GAP_C01", "a-new", "g-new")]


def test_ties_on_one_call_go_to_what_the_lead_said_then_the_primary_then_the_minute_then_the_id(su):
    said_beats_assessed = agreement(
        su, gap("g-ai", "GAP_C01", "assessed", primary=True, minute=0.5), gap("g-said", "GAP_C01", "said", minute=8.0)
    )
    assert shown(said_beats_assessed) == [("ai_only", "GAP_C01", "g-said", None)]
    primary = agreement(
        su, gap("g-a", "GAP_C01", "said", minute=1.0), gap("g-b", "GAP_C01", "said", minute=5.0, primary=True)
    )
    assert shown(primary) == [("ai_only", "GAP_C01", "g-b", None)]
    minute = agreement(su, gap("g-a", "GAP_C01", "said", minute=5.0), gap("g-b", "GAP_C01", "said", minute=2.0))
    assert shown(minute) == [("ai_only", "GAP_C01", "g-b", None)]
    item_id = agreement(su, gap("g-b", "GAP_C01", "advisor"), gap("g-a", "GAP_C01", "advisor"))
    assert shown(item_id) == [("advisor_only", "GAP_C01", "g-a", None)]


def test_gaps_on_different_calls_still_match(su):
    r = agreement(su, gap("g1", "GAP_C02", "assessed", at=DAY1), gap("a1", "GAP_C02", "advisor", at=DAY3))
    assert shown(r) == [("match", "GAP_C02", "a1", "g1")]
    assert r["gaps"][0]["item"]["call_id"] != r["gaps"][0]["lead_item"]["call_id"]


def test_the_result_does_not_depend_on_the_order_rows_were_written(su):
    rows = [
        gap("g1", "GAP_C01", "said"),
        gap("g2", "GAP_C02", "assessed", at=DAY2),
        gap("a1", "GAP_C02", "advisor", at=DAY3),
        gap("a2", None, "advisor"),
    ]
    assert agreement(su, *rows) == agreement(su, *reversed(rows))


# ---------------------------------------------------------------------------
# the earlier imported analysis, and gaps that belong to neither side
# ---------------------------------------------------------------------------


def test_the_imported_shape_is_read_without_importing_again(su):
    # the earlier import stores every gap on a stated row: the advisor's carry gap_source only
    r = agreement(
        su,
        gap("i1", "GAP_C01", "said"),
        gap("i2", "GAP_C01", "advisor_imported"),
        gap("i3", "GAP_C02", "said_no_source"),
        gap("i4", "GAP_C03", "advisor_imported"),
    )
    assert (r["agreement"], r["lead_gaps"], r["advisor_gaps"]) == ("match", 2, 2)
    assert shown(r) == [
        ("match", "GAP_C01", "i2", "i1"),
        ("ai_only", "GAP_C02", "i3", None),
        ("advisor_only", "GAP_C03", "i4", None),
    ]
    assert r["gaps"][1]["item"]["source"] == "self_stated"  # no source given: the lead's words


def test_a_self_stated_gap_quoted_from_the_advisor_is_on_neither_side(su):
    r = agreement(su, gap("x1", "GAP_C01", "said_in_advisor_turn"), gap("a1", "GAP_C01", "advisor"))
    assert (r["agreement"], r["lead_gaps"], r["advisor_gaps"]) == ("advisor_only", 0, 1)


def test_other_kinds_and_other_leads_are_ignored(su):
    r = agreement(
        su,
        gap("p1", "PAIN_C01", "said", kind="pain"),
        gap("o1", "GAP_C01", "said", lead="T-A1-004"),
    )
    assert r["agreement"] == "none"


# ---------------------------------------------------------------------------
# api.open_lead and privileges
# ---------------------------------------------------------------------------


def test_open_lead_returns_the_comparison_and_the_assessed_items(as_user):
    pa = as_user("pa_a1")
    setup = [gap("g1", "GAP_C01", "assessed"), gap("a1", "GAP_C02", "advisor")]
    page = pa.call("open_lead", rollback=True, setup=setup, p_lead_id=LEAD)
    assert page["skill_gaps"]["agreement"] == "does_not_match"
    assert shown(page["skill_gaps"]) == [("ai_only", "GAP_C01", "g1", None), ("advisor_only", "GAP_C02", "a1", None)]
    assessed = next(i for i in page["items"] if i["item_id"] == "g1")
    assert assessed["source"] == "ai_assessed" and assessed["detail"]["confidence"] == "high"
    plain = pa.call("open_lead", p_lead_id=LEAD)
    assert plain["skill_gaps"] == {"agreement": "none", "lead_gaps": 0, "advisor_gaps": 0, "gaps": []}


def test_the_comparison_function_is_closed_to_the_api_roles(su):
    oid = su.execute("select 'private.gap_agreement(text)'::regprocedure::oid").fetchone()[0]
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
def test_no_web_role_can_call_it_directly(as_user, key):
    with pytest.raises(ApiError) as info:
        as_user(key).query("select private.gap_agreement('T-A1-003')")
    assert info.value.sqlstate == "42501"


# ---------------------------------------------------------------------------
# the down file
# ---------------------------------------------------------------------------


def test_the_down_file_deletes_assessed_rows_and_restores_the_three_sources(server):
    name = f"hub_test_{os.getpid()}_gapdown"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        pgtest.migrate_up(url)
        with psycopg.connect(url, autocommit=True) as su:
            su.execute("insert into private.lead (lead_id, status_bucket, stage) values ('T-GAP-1', 'fu', 'followup')")
            su.execute(*gap("keep", "GAP_C01", "said", lead="T-GAP-1"))
            su.execute(*gap("drop", "GAP_C02", "assessed", lead="T-GAP-1"))
        pgtest.apply_files(url, [pgtest.MIGRATIONS_DOWN_DIR / MIGRATION])
        with psycopg.connect(url, autocommit=True) as su:
            left = su.execute("select item_id, source from private.lead_item order by item_id").fetchall()
            assert left == [("keep", "stated")]
            assert su.execute("select to_regprocedure('private.gap_agreement(text)')").fetchone()[0] is None
            with pytest.raises(psycopg.errors.CheckViolation):
                su.execute(*gap("again", "GAP_C02", "assessed", lead="T-GAP-1"))
        pgtest.apply_files(url, [pgtest.MIGRATIONS_DIR / MIGRATION])  # and up again
        with psycopg.connect(url, autocommit=True) as su:
            su.execute(*gap("again", "GAP_C02", "assessed", lead="T-GAP-1"))
            r = su.execute("select private.gap_agreement('T-GAP-1')").fetchone()[0]
            assert r["agreement"] == "ai_only" and r["lead_gaps"] == 2
    finally:
        pgtest.drop_database(server, name)
