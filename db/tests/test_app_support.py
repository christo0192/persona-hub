"""The app-support functions of 20261203000700: who am I, filter options, the home breakdown,
persona pages, program facts and playbook snippets, the access log, users and people, the work
calendar list, the Ops page, and the second version of open_lead. The role matrix, anon, rate
limits and the access log for every one of them are in test_role_matrix.py and
test_rate_and_log.py."""

from __future__ import annotations

import os
from datetime import date, datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

import pgtest
from helpers import (
    FACT_CURRENT,
    FACT_DRAFT,
    IST,
    SNIPPET_ACTIVE,
    SNIPPET_DRAFT,
    Api,
    ApiError,
    expect_error,
    list_all,
)

MIGRATION = "20261203000700_app_support.sql"


def total(api: Api, filters: dict) -> int:
    return api.call("list_leads", p_filters=filters, p_size=1)["total"]


def raw(api: Api, statement: str, params: list, rollback: bool = False):
    """Call a function with typed arrays (Api.call sends lists as jsonb)."""
    return api.query(statement, params, rollback=rollback)[0][0]


# ---------------------------------------------------------------------------
# me
# ---------------------------------------------------------------------------


def test_me_for_a_pa(as_user, world):
    me = as_user("pa_a1").call("me")
    assert me["email"] == "pa.a1@example.test"
    assert me["name"] == "Fixture Advisor A1"
    assert me["role"] == "pa" and me["scope"] == "own"
    assert me["pod"] == "Pod North"
    assert me["person_id"] == world.person_ids["pa_a1"]
    assert me["manager"] == {"person_id": world.person_ids["mgr_a"], "name": "Fixture Manager A"}
    assert me["reports"] == 0
    assert me["leads_in_scope"] == len(world.scope["pa_a1"])
    assert me["maintenance"] is False
    assert me["today"] == "2026-12-02"


def test_me_for_a_manager_and_leadership(as_user, world):
    mgr = as_user("mgr_a").call("me")
    assert mgr["role"] == "manager" and mgr["scope"] == "team"
    assert mgr["reports"] == 3  # pa_a1, pa_a2, pa_disabled; pa_left is inactive in HR
    assert mgr["leads_in_scope"] == len(world.scope["mgr_a"])
    assert mgr["manager"]["name"] == "Fixture Director"
    leader = as_user("leader").call("me")
    assert leader["role"] == "leadership" and leader["scope"] == "all"
    assert leader["name"] is None and leader["manager"] is None and leader["person_id"] is None
    assert leader["leads_in_scope"] == len(world.all_leads)
    admin = as_user("admin").call("me")
    assert admin["role"] == "admin" and admin["leads_in_scope"] == len(world.all_leads)


def test_me_reports_maintenance(as_user):
    setup = [("update private.app_flag set value = 'true' where name = 'maintenance'", [])]
    assert as_user("pa_a1").call("me", rollback=True, setup=setup)["maintenance"] is True


# ---------------------------------------------------------------------------
# lead_filter_options
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["pa_a1", "mgr_a", "mgr_b", "leader"])
def test_filter_options_match_list_leads(as_user, world, key):
    api = as_user(key)
    opts = api.call("lead_filter_options")
    assert opts["total"] == len(world.scope[key])
    assert [b["bucket"] for b in opts["buckets"]] == ["dcd", "fu", "int", "ni", "other"]
    assert opts["default_buckets"] == ["dcd", "fu", "int", "ni"]
    assert sum(b["leads"] for b in opts["buckets"]) == opts["total"]
    for bucket in opts["buckets"]:
        if bucket["leads"]:
            assert total(api, {"buckets": [bucket["bucket"]]}) == bucket["leads"]
        for status in bucket["statuses"]:
            assert total(api, {"buckets": [bucket["bucket"]], "statuses": [status["status"]]}) == status["leads"]
    assert len(opts["stages"]) == 12
    assert sum(s["leads"] for s in opts["stages"]) == opts["total"]
    for stage in opts["stages"]:
        if stage["leads"]:
            assert total(api, {"stages": [stage["stage"]]}) == stage["leads"]
    for todo in opts["todo"]:
        assert total(api, {"todo": todo["todo"]}) == todo["leads"]
    codes = [p["code"] for p in opts["personas"]]
    assert {"P01", "P02", "P03", "PROV", "NCP", "LOG", "NMP", "INSUF"} <= set(codes)
    for persona in opts["personas"]:
        assert total(api, {"personas": [persona["code"]]}) == persona["leads"]
    assert next(p for p in opts["personas"] if p["code"] == "P01")["name"] == "Fixture persona 1"
    assert opts["enrolled"]["yes"] == total(api, {"enrolled": True})
    assert opts["enrolled"]["yes"] + opts["enrolled"]["no"] == opts["total"]
    assert opts["prior_customer"]["yes"] == total(api, {"prior_customer": True})


def test_filter_options_people_by_role(as_user, world):
    ids = world.person_ids
    pa = as_user("pa_a1").call("lead_filter_options")
    assert pa["people_filters"] == "none" and pa["pas"] is None and pa["pods"] is None

    mgr = as_user("mgr_a").call("lead_filter_options")
    assert mgr["people_filters"] == "pa" and mgr["pods"] is None
    assert {p["person_id"] for p in mgr["pas"]} == {ids["pa_a1"], ids["pa_a2"], ids["mgr_a"], ids["pa_left"]}
    for p in mgr["pas"]:
        assert total(as_user("mgr_a"), {"pa": p["person_id"]}) == p["leads"]

    other = as_user("mgr_b").call("lead_filter_options")
    assert {p["person_id"] for p in other["pas"]} == {ids["pa_b1"], ids["pa_bulk"]}

    leader = as_user("leader")
    lead = leader.call("lead_filter_options")
    assert lead["people_filters"] == "pod_and_pa"
    assert {p["pod"]: p["leads"] for p in lead["pods"]} == {"Pod North": 11, "Pod South": 128}
    for pod in lead["pods"]:
        assert total(leader, {"pod": pod["pod"]}) == pod["leads"]
    owners = {f["owner"] for f in world.leads.values() if f["owner"]}
    assert {p["person_id"] for p in lead["pas"]} == {ids[k] for k in owners}
    north = leader.call("lead_filter_options", p_pod="Pod North")
    assert north["pod"] == "Pod North"
    assert {p["person_id"] for p in north["pas"]} == {ids["pa_a1"], ids["pa_a2"], ids["mgr_a"], ids["pa_left"]}
    for p in north["pas"]:
        assert total(leader, {"pod": "Pod North", "pa": p["person_id"]}) == p["leads"]
    assert leader.call("lead_filter_options", p_pod="No Such Pod")["pas"] == []


@pytest.mark.parametrize(("key", "pod"), [("pa_a1", "Pod North"), ("mgr_a", "Pod North"), ("leader", ""),
                                          ("leader", "x" * 101)])
def test_filter_options_pod_argument(as_user, key, pod):
    expect_error("invalid_argument", as_user(key).call, "lead_filter_options", p_pod=pod)


# ---------------------------------------------------------------------------
# home_breakdown
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["pa_a1", "mgr_a", "mgr_b", "leader", "admin"])
def test_home_breakdown_agrees_with_home_counts(as_user, world, key):
    api = as_user(key)
    counts = api.call("home_counts")
    hb = api.call("home_breakdown")
    n = len(world.scope[key])
    assert sum(x["leads"] for x in hb["persona_mix"]) == n
    assert sum(x["leads"] for x in hb["by_status"]) == n
    rows = list_all(api)
    for theme in hb["top_objections"]:
        assert theme["leads"] == sum(1 for r in rows if theme["theme"] in r["objection_themes"])
    if world.users[key].role == "pa":
        assert hb["by_owner"] is None and hb["by_pod"] is None
        return
    owners = hb["by_owner"]
    assert sum(o["leads"] for o in owners) == n
    assert sum(o["calls_today"] for o in owners) == counts["calls_today"]
    assert sum(o["promises_due"] for o in owners) == counts["promises_due"]
    assert sum(o["going_quiet"] for o in owners) == counts["going_quiet"]
    assert sum(o["enrolled"] for o in owners) == counts["enrolled"]
    assert sum(o["my_leads"] for o in owners) == counts["my_leads"]
    assert sum(o["calls"] for o in owners) == counts["calls"]
    in_scope_owners = {world.person_ids.get(world.leads[lead]["owner"]) for lead in world.scope[key]}
    assert {o["person_id"] for o in owners} == in_scope_owners
    if world.users[key].role == "manager":
        assert hb["by_pod"] is None
    else:
        assert sum(p["leads"] for p in hb["by_pod"]) == n
        assert sum(p["ready_to_enrol"] for p in hb["by_pod"]) == counts["ready_to_enrol"]


def test_home_breakdown_counts_enrolments_this_month(as_user, su):
    setup = [("update private.lead set enrolled = true, sale_date = '2026-12-01' where lead_id = 'T-A1-003'", []),
             ("update private.lead set enrolled = true, sale_date = '2026-11-30' where lead_id = 'T-A1-004'", [])]
    hb = as_user("mgr_a").call("home_breakdown", rollback=True, setup=setup)
    assert hb["month_start"] == "2026-12-01"
    assert sum(o["enrolled_this_month"] for o in hb["by_owner"]) >= 1
    row = next(o for o in hb["by_owner"] if o["name"] == "Fixture Advisor A1")
    expected = su.execute(
        "select count(*) from private.lead where owner_person_id = (select person_id from private.person "
        "where email = 'pa.a1@example.test') and enrolled and sale_date >= '2026-12-01'").fetchone()[0]
    assert row["enrolled_this_month"] == expected + 1


# 20261220002700_home_dcd: every by_owner and by_pod row counts its leads in the dcd bucket
# (Discovery call done), on the same base as the other counts, so each figure equals the total
# the leads list gives for the same caller, that row's pa or pod and buckets ["dcd"].

def world_pod(world, lead: str) -> str:
    return "Pod North" if world.leads[lead]["group"] in ("A1", "A2", "MA", "L") else "Pod South"


@pytest.mark.parametrize("key", ["mgr_a", "mgr_b", "mgr_top", "leader", "admin"])
def test_home_breakdown_dcd_equals_the_leads_list(as_user, world, key):
    api = as_user(key)
    hb = api.call("home_breakdown")
    counts = api.call("home_counts")
    dcd = {lead for lead in world.scope[key] if world.leads[lead]["bucket"] == "dcd"}
    assert dcd, "the fixture world has dcd leads in every scope used here"
    owners = hb["by_owner"]
    assert all(isinstance(o["dcd"], int) for o in owners)
    for o in owners:
        if o["person_id"] is None:
            assert o["dcd"] == sum(1 for lead in dcd if world.leads[lead]["owner"] is None)
        else:
            assert o["dcd"] == total(api, {"pa": o["person_id"], "buckets": ["dcd"]}), o
            assert o["dcd"] <= o["my_leads"] <= o["leads"]
    assert sum(o["dcd"] for o in owners) == len(dcd) == counts["by_bucket"]["dcd"]
    assert total(api, {"buckets": ["dcd"]}) == len(dcd)
    if world.users[key].role == "manager":
        assert hb["by_pod"] is None
        return
    for p in hb["by_pod"]:
        assert p["dcd"] == total(api, {"pod": p["pod"], "buckets": ["dcd"]}), p
        assert p["dcd"] == sum(1 for lead in dcd if world_pod(world, lead) == p["pod"])
    assert sum(p["dcd"] for p in hb["by_pod"]) == len(dcd)


def test_home_breakdown_dcd_follows_removed_pod_and_enrolment(as_user, world):
    """A removed lead leaves every count; a lead without a pod is in the No pod row; an enrolled
    lead whose status is still Discovery call done stays counted, as in the leads list."""
    south = sorted(lead for lead, f in world.leads.items() if f["bucket"] == "dcd" and f["group"] == "BULK")
    removed, podless, enrolled = south[:3]
    setup = [("update private.lead set removed_at = now() where lead_id = %s", [removed]),
             ("update private.lead set pod = null where lead_id = %s", [podless]),
             ("update private.lead set enrolled = true, stage = 'enrolled' where lead_id = %s", [enrolled])]
    leader = as_user("leader")
    before = leader.call("home_breakdown")
    after = leader.call("home_breakdown", rollback=True, setup=setup)
    pods_before = {p["pod"]: p for p in before["by_pod"]}
    pods_after = {p["pod"]: p for p in after["by_pod"]}
    assert None not in pods_before
    assert pods_after["Pod South"]["dcd"] == pods_before["Pod South"]["dcd"] - 2
    assert pods_after[None]["dcd"] == pods_after[None]["leads"] == 1
    assert pods_after["Pod North"]["dcd"] == pods_before["Pod North"]["dcd"]
    owner = world.person_ids["pa_bulk"]
    row_before = next(o for o in before["by_owner"] if o["person_id"] == owner)
    row_after = next(o for o in after["by_owner"] if o["person_id"] == owner)
    # the owner row holds the lead without a pod; only the removed one leaves it
    assert row_after["dcd"] == row_before["dcd"] - 1
    assert sum(o["dcd"] for o in after["by_owner"]) == sum(o["dcd"] for o in before["by_owner"]) - 1
    listed = leader.call("list_leads", rollback=True, setup=setup, p_filters={"buckets": ["dcd"]}, p_size=1)
    assert listed["total"] == sum(p["dcd"] for p in after["by_pod"])


def test_home_breakdown_dcd_for_an_advisor_is_not_given(as_user):
    hb = as_user("pa_a1").call("home_breakdown")
    assert hb["by_owner"] is None and hb["by_pod"] is None


# ---------------------------------------------------------------------------
# personas and persona_page
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["pa_a1", "mgr_b", "leader"])
def test_personas_list(as_user, key):
    api = as_user(key)
    result = api.call("personas")
    pids = [p["pid"] for p in result["personas"]]
    assert pids[:3] == ["P01", "P02", "P03"]
    p01 = result["personas"][0]
    # rows without a nightly source are the approved analysis (20261207001400, test_persona_figures.py)
    assert p01["stats"] == {"kind": "approved", "as_of": "2026-12-01", "stats": {"leads": 2, "marker": "latest"},
                            "approved": None}  # fmt: skip
    assert p01["portrait"] == "Fixture portrait 1"
    for persona in result["personas"]:
        assert persona["in_scope"]["placed"] == total(api, {"personas": [persona["pid"]]})
    for group in result["groups"]:
        assert group["leads"] == total(api, {"personas": [group["code"]]})


def test_persona_page(as_user):
    page = as_user("pa_a1").call("persona_page", p_pid="P01")
    assert page["persona"]["name"] == "Fixture persona 1"
    assert page["persona"]["mix_up_with"] == "P02" and page["persona"]["mix_up_with_name"] == "Fixture persona 2"
    assert page["persona"]["confirm_by_asking"] == "Fixture confirm question 1"
    assert page["persona"]["discovery_questions"] == ["Fixture question 1a"]
    assert page["stats"]["stats"]["marker"] == "latest"
    assert page["approaches_as_of"] == "2026-12-01"
    codes = [(a["objection_theme"], a["approach_code"]) for a in page["approaches"]]
    assert codes == [("OBJ_C01", "APP_C01"), ("OBJ_C01", "APP_C02")]  # the older statistics are not shown
    examples = page["approaches"][0]["examples"]
    assert len(examples) == 2  # the missing exchange id is dropped
    for example in examples:
        assert set(example) == {"objection_theme", "approach_code", "advisor_reply_summary", "advisor_turn", "outcome"}
    assert [s["snippet_id"] for s in page["snippets"]] == [SNIPPET_ACTIVE]
    assert [f["fact_id"] for f in page["facts"]] == [FACT_CURRENT]


def test_persona_page_hides_examples_from_removed_and_erased_leads(as_user):
    setup = [("update private.lead set removed_at = now() where lead_id = 'T-A1-001'", []),
             ("insert into private.erasure_suppression (lead_id, requested_by) values ('T-B1-001', 'fixture')", [])]
    page = as_user("leader").call("persona_page", rollback=True, setup=setup, p_pid="P01")
    assert page["approaches"][0]["examples"] == []


def test_persona_page_counts_only_the_callers_scope(as_user, world):
    for key in ("pa_a1", "mgr_b", "leader"):
        api = as_user(key)
        page = api.call("persona_page", p_pid="P02")
        assert page["in_scope"]["placed"] == total(api, {"personas": ["P02"]})
        assert page["approaches"] == [] and page["approaches_as_of"] is None


@pytest.mark.parametrize(("pid", "error"), [("P77", "not_found"), ("p01", "invalid_argument"),
                                            ("X1", "invalid_argument"), (None, "invalid_argument"),
                                            ("P001", "invalid_argument")])
def test_persona_page_arguments(as_user, pid, error):
    expect_error(error, as_user("pa_a1").call, "persona_page", p_pid=pid)


# ---------------------------------------------------------------------------
# open_lead, version 2
# ---------------------------------------------------------------------------


def test_open_lead_returns_exchanges_and_item_detail(as_user):
    page = as_user("pa_a1").call("open_lead", p_lead_id="T-A1-001")
    assert [x["exchange_id"] for x in page["exchanges"]] == ["X-T-A1-001-1"]
    exchange = page["exchanges"][0]
    assert exchange["lead_quote"] == "Fixture lead quote" and exchange["outcome"] == "advanced"
    assert exchange["call_no"] == 1
    assert all("detail" in item for item in page["items"])
    other = as_user("pa_a1").call("open_lead", p_lead_id="T-A1-002")
    question = next(i for i in other["items"] if i["kind"] == "question")
    assert question["detail"] == {"answered": False}
    assert other["exchanges"] == []
    expect_error("not_found", as_user("pa_b1").call, "open_lead", p_lead_id="T-A1-001")


STORY = {
    "text": "Synthetic story: started unsure about time, then asked about weekend batches zebrastory.",
    "what_changed": "Synthetic change: now asking about the fee plan.",
    "as_of_call_id": "C-T-A1-003-2",
    "as_of_call_at": "2026-11-05T10:03:00+05:30",
    "calls_covered": 2,
    "model": "synthetic-model",
    "stale": False,
}


def story_card(story=None, extra_key=None) -> dict:
    card = {"summary": "Synthetic summary T-A1-003", "situation": "Synthetic situation text",
            "pains": [{"quote": "Synthetic pain quote"}]}
    if story is not None:
        card["story"] = story
    if extra_key:
        card[extra_key] = {"anything": [1, "two"]}
    return card


def set_card(card: dict):
    return ("update private.lead_insight set card = %s where lead_id = 'T-A1-003'", [Jsonb(card)])


def test_open_lead_passes_the_story_through_unchanged(as_user):
    pa = as_user("pa_a1")
    with_story = story_card(STORY, extra_key="future_key")
    page = pa.call("open_lead", rollback=True, setup=[set_card(with_story)], p_lead_id="T-A1-003")
    assert page["insight"]["card"] == with_story  # story and unknown keys arrive exactly as stored
    stale = dict(STORY, stale=True, what_changed=None)
    page = pa.call("open_lead", rollback=True, setup=[set_card(story_card(stale))], p_lead_id="T-A1-003")
    assert page["insight"]["card"]["story"] == stale
    page = pa.call("open_lead", rollback=True, setup=[set_card(story_card())], p_lead_id="T-A1-003")
    assert "story" not in page["insight"]["card"]
    assert page["insight"]["card"]["situation"] == "Synthetic situation text"


def test_the_story_is_not_searchable(as_user, su):
    leader = as_user("leader")
    setup = [set_card(story_card(STORY))]
    assert leader.call("search_leads", rollback=True, setup=setup, p_q="zebrastory")["rows"] == []
    # the same word in the summary is found, so the search itself works
    in_summary = story_card(STORY)
    in_summary["summary"] = "Synthetic summary zebrastory"
    rows = leader.call("search_leads", rollback=True, setup=[set_card(in_summary)], p_q="zebrastory")["rows"]
    assert [r["lead_id"] for r in rows] == ["T-A1-003"]
    with su.transaction(force_rollback=True):
        su.execute(*set_card(story_card(STORY)))
        tsv = su.execute("select jsonb_to_tsvector('simple'::regconfig, card - 'story', '[\"string\"]'::jsonb)::text"
                         " from private.lead_insight where lead_id = 'T-A1-003'").fetchone()[0]
    assert "zebrastory" not in tsv and "weekend" not in tsv and "situation" in tsv


# ---------------------------------------------------------------------------
# Reference tables
# ---------------------------------------------------------------------------


def test_taxonomy_labels_for_active_users_only(as_user):
    assert as_user("pa_a1").query("select code from app.taxonomy_label order by code") == [
        ("APP_C01",), ("OBJ_C01",), ("PAIN_C01",)]
    for key in ("nobody", "pa_left", "pa_disabled", "outsider"):
        assert as_user(key).query("select * from app.taxonomy_label") == []
    with pytest.raises(ApiError) as info:
        as_user(None).query("select * from app.taxonomy_label")
    assert info.value.sqlstate == "42501"
    with pytest.raises(ApiError) as info:
        as_user("admin").query("insert into app.taxonomy_label (code, kind, label) values ('X_1', 'other', 'x')")
    assert info.value.sqlstate == "42501"


def test_draft_facts_are_hidden_from_plain_selects(as_user, su):
    assert as_user("pa_a1").query("select fact_id from app.program_fact") == [(FACT_CURRENT,)]
    qual = su.execute(
        "select qual from pg_policies where schemaname = 'app' and tablename = 'program_fact'").fetchone()[0]
    assert "approved_at IS NOT NULL" in qual


def test_worker_persona_view_matches_its_table(su):
    cols = """select a.attname from pg_attribute a
              where a.attrelid = %s::regclass and a.attnum > 0 and not a.attisdropped order by a.attnum"""
    assert [r[0] for r in su.execute(cols, ["worker.persona"]).fetchall()] == [
        r[0] for r in su.execute(cols, ["app.persona"]).fetchall()]
    assert su.execute("select has_table_privilege('hub_worker', 'worker.persona', 'select')").fetchone()[0]
    assert not su.execute("select has_table_privilege('hub_worker', 'worker.persona', 'update')").fetchone()[0]


# ---------------------------------------------------------------------------
# Program facts
# ---------------------------------------------------------------------------


def facts(api: Api, include_retired=False) -> dict[int, dict]:
    return {f["fact_id"]: f for f in api.call("admin_list_program_facts", p_include_retired=include_retired)}


def test_fact_life_cycle(as_user):
    leader = as_user("leader")
    pa = as_user("pa_a1")
    listed = facts(leader)
    assert listed[FACT_CURRENT]["state"] == "current" and listed[FACT_DRAFT]["state"] == "draft"

    result = leader.call("admin_set_program_fact_state", p_fact_id=FACT_DRAFT, p_action="approve")
    assert result == {"ok": True, "fact_id": FACT_DRAFT, "state": "current", "retired_previous": 1}
    assert pa.query("select text from app.program_fact") == [("Fixture fact, draft",)]
    assert FACT_CURRENT not in facts(leader)
    everything = facts(leader, include_retired=True)
    assert everything[FACT_CURRENT]["state"] == "retired"
    assert everything[FACT_DRAFT]["approved_by"] == "leader@example.test"

    # an approved fact is not edited in place: saving it makes the next version as a draft
    saved = leader.call("admin_save_program_fact", p_topic="fee_plan", p_text=" New wording ",
                        p_value={"weeks": 16}, p_fact_id=FACT_DRAFT)
    assert saved["fact_id"] not in (FACT_CURRENT, FACT_DRAFT) and saved["version"] == 3
    assert pa.query("select text from app.program_fact") == [("Fixture fact, draft",)]
    edited = leader.call("admin_save_program_fact", p_topic="fee_plan", p_text="Newer wording",
                         p_fact_id=saved["fact_id"])
    assert edited["fact_id"] == saved["fact_id"] and edited["version"] == 3
    assert facts(leader)[saved["fact_id"]]["text"] == "Newer wording"
    expect_error("invalid_argument", leader.call, "admin_save_program_fact", p_topic="other_topic", p_text="x",
                 p_fact_id=FACT_DRAFT)

    expect_error("invalid_state", leader.call, "admin_set_program_fact_state", p_fact_id=FACT_DRAFT,
                 p_action="approve")
    expect_error("invalid_state", leader.call, "admin_set_program_fact_state", p_fact_id=FACT_DRAFT,
                 p_action="delete")
    assert leader.call("admin_set_program_fact_state", p_fact_id=saved["fact_id"], p_action="delete")["state"] == \
        "deleted"
    assert leader.call("admin_set_program_fact_state", p_fact_id=FACT_DRAFT, p_action="retire")["state"] == "retired"
    assert pa.query("select text from app.program_fact") == []
    expect_error("invalid_state", leader.call, "admin_set_program_fact_state", p_fact_id=FACT_DRAFT,
                 p_action="retire")
    expect_error("not_found", leader.call, "admin_set_program_fact_state", p_fact_id=999999, p_action="retire")
    expect_error("not_found", leader.call, "admin_save_program_fact", p_topic="fee_plan", p_text="x",
                 p_fact_id=999999)


def test_new_fact_topic_starts_at_version_one(as_user):
    admin = as_user("admin")
    saved = admin.call("admin_save_program_fact", rollback=True, p_topic="batch_start", p_text="Fixture batch")
    assert saved["version"] == 1 and saved["state"] == "draft"


@pytest.mark.parametrize("kwargs", [
    {"p_topic": "Fee", "p_text": "x"},
    {"p_topic": None, "p_text": "x"},
    {"p_topic": "fee_plan", "p_text": "   "},
    {"p_topic": "fee_plan", "p_text": None},
    {"p_topic": "fee_plan", "p_text": "x" * 4001},
    {"p_topic": "fee_plan", "p_text": "x", "p_value": {"v": "x" * 4000}},
])
def test_fact_arguments(as_user, kwargs):
    expect_error("invalid_argument", as_user("admin").call, "admin_save_program_fact", rollback=True, **kwargs)


@pytest.mark.parametrize("action", ["publish", None, ""])
def test_fact_state_actions(as_user, action):
    expect_error("invalid_argument", as_user("admin").call, "admin_set_program_fact_state", rollback=True,
                 p_fact_id=FACT_DRAFT, p_action=action)


def test_fact_list_arguments(as_user):
    expect_error("invalid_argument", as_user("admin").call, "admin_list_program_facts", p_topic="Bad Topic")
    assert [f["fact_id"] for f in as_user("admin").call("admin_list_program_facts", p_topic="no_topic")] == []


# ---------------------------------------------------------------------------
# Playbook snippets
# ---------------------------------------------------------------------------

SAVE_SNIPPET = (
    "select api.admin_save_playbook_snippet(p_pid => %s, p_trigger_kind => %s, p_trigger_code => %s, "
    "p_text => %s, p_fact_ids => %s::bigint[], p_evidence_exchange_ids => %s::text[], p_snippet_id => %s)"
)


def save_snippet(api: Api, pid="P01", kind="objection", code="OBJ_C02", text="Fixture snippet text", facts=(),
                 evidence=(), snippet_id=None, rollback=False):
    return raw(api, SAVE_SNIPPET, [pid, kind, code, text, list(facts), list(evidence), snippet_id], rollback)


def snippets(api: Api, include_retired=True) -> dict[int, dict]:
    return {s["snippet_id"]: s for s in api.call("admin_list_playbook_snippets", p_include_retired=include_retired)}


def test_snippet_life_cycle(as_user):
    leader = as_user("leader")
    pa = as_user("pa_a1")
    listed = snippets(leader, include_retired=False)
    assert listed[SNIPPET_ACTIVE]["state"] == "active" and listed[SNIPPET_DRAFT]["state"] == "draft"

    result = leader.call("admin_set_playbook_snippet_state", p_snippet_id=SNIPPET_DRAFT, p_action="approve")
    assert result["state"] == "active" and result["deactivated_previous"] == 1
    assert pa.query("select snippet_id from app.playbook_snippet") == [(SNIPPET_DRAFT,)]
    assert snippets(leader)[SNIPPET_ACTIVE]["state"] == "retired"
    assert SNIPPET_ACTIVE not in snippets(leader, include_retired=False)

    saved = save_snippet(leader, code="OBJ_C01", facts=[FACT_CURRENT, FACT_CURRENT],
                         evidence=["X-T-A1-001-1", "X-T-B1-001-1"], snippet_id=SNIPPET_DRAFT)
    assert saved["version"] == 3 and saved["evidence_n"] == 2 and saved["evidence_enrolled"] == 0
    row = snippets(leader)[saved["snippet_id"]]
    assert row["fact_ids"] == [FACT_CURRENT] and row["state"] == "draft"
    expect_error("invalid_argument", save_snippet, leader, code="OBJ_C09", snippet_id=SNIPPET_DRAFT)
    edited = save_snippet(leader, code="OBJ_C01", text="Edited draft", snippet_id=saved["snippet_id"])
    assert edited["snippet_id"] == saved["snippet_id"] and edited["version"] == 3

    assert leader.call("admin_set_playbook_snippet_state", p_snippet_id=SNIPPET_DRAFT, p_action="retire")["state"] \
        == "retired"
    assert pa.query("select snippet_id from app.playbook_snippet") == []
    expect_error("invalid_state", leader.call, "admin_set_playbook_snippet_state", p_snippet_id=SNIPPET_DRAFT,
                 p_action="retire")
    expect_error("invalid_state", leader.call, "admin_set_playbook_snippet_state", p_snippet_id=SNIPPET_DRAFT,
                 p_action="delete")
    assert leader.call("admin_set_playbook_snippet_state", p_snippet_id=saved["snippet_id"],
                       p_action="delete")["state"] == "deleted"
    expect_error("not_found", leader.call, "admin_set_playbook_snippet_state", p_snippet_id=999999,
                 p_action="approve")


def test_snippet_approval_needs_current_facts(as_user):
    admin = as_user("admin")
    draft = save_snippet(admin, facts=[FACT_DRAFT])
    expect_error("invalid_state", admin.call, "admin_set_playbook_snippet_state", p_snippet_id=draft["snippet_id"],
                 p_action="approve")
    generic = save_snippet(admin, pid=None, kind="pain", code="PAIN_C01", facts=[FACT_CURRENT])
    assert admin.call("admin_set_playbook_snippet_state", p_snippet_id=generic["snippet_id"],
                      p_action="approve")["state"] == "active"
    page = as_user("pa_a1").call("persona_page", p_pid="P02")
    assert [s["snippet_id"] for s in page["snippets"]] == [generic["snippet_id"]]  # a snippet with no persona


@pytest.mark.parametrize("kwargs", [
    {"pid": "P77"}, {"pid": "p01"}, {"kind": "gap"}, {"code": "obj_c01"}, {"text": " "}, {"text": "x" * 4001},
    {"facts": [999999]}, {"facts": list(range(1, 22))}, {"evidence": ["X-NOT-THERE"]}, {"evidence": ["bad id!"]},
    {"evidence": [f"X-{n}" for n in range(51)]},
])
def test_snippet_arguments(as_user, kwargs):
    expect_error("invalid_argument", save_snippet, as_user("admin"), rollback=True, **kwargs)


def test_snippet_evidence_from_a_removed_lead_is_refused(as_user, su):
    su.execute("update private.lead set removed_at = now() where lead_id = 'T-B1-001'")
    try:
        expect_error("invalid_argument", save_snippet, as_user("admin"), rollback=True, evidence=["X-T-B1-001-1"])
    finally:
        su.execute("update private.lead set removed_at = null where lead_id = 'T-B1-001'")


# ---------------------------------------------------------------------------
# Access log
# ---------------------------------------------------------------------------


@pytest.fixture
def log_rows(su, world):
    user = world.users["pa_a2"]
    base = datetime(2026, 11, 10, 12, 0, tzinfo=IST)
    su.execute(
        """insert into private.access_log (user_id, app_role, action, lead_id, filters, rows_returned, at)
           select %s, 'pa', case when mod(g, 3) = 0 then 'search' else 'open_lead' end, 'T-A2-001', '{}', 1,
                  %s + make_interval(hours => g / 2)
           from generate_series(1, 120) as g""",
        [user.user_id, base],
    )
    yield user
    su.execute("delete from private.access_log where user_id = %s", [user.user_id])


def test_access_log_pages_by_keyset(as_user, log_rows):
    leader = as_user("leader")
    seen, cursor = [], None
    for _ in range(10):
        page = leader.call("admin_access_log", p_email="PA.A2@example.test", p_cursor=cursor, p_size=50)
        seen.extend(page["rows"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == 120 and len({r["id"] for r in seen}) == 120
    keys = [(r["at"], r["id"]) for r in seen]
    assert keys == sorted(keys, reverse=True)
    assert {r["email"] for r in seen} == {"pa.a2@example.test"}
    assert {r["name"] for r in seen} == {"Fixture Advisor A2"}


def test_access_log_filters(as_user, log_rows):
    admin = as_user("admin")
    day = admin.call("admin_access_log", p_email="pa.a2@example.test", p_from=date(2026, 11, 11),
                     p_to=date(2026, 11, 11), p_size=100)["rows"]
    # 12:00 IST on 10 Nov plus g/2 hours: 11 Nov IST covers g = 24 to 71
    assert len(day) == 48
    searches = admin.call("admin_access_log", p_email="pa.a2@example.test", p_action="search", p_size=100)["rows"]
    assert len(searches) == 40 and {r["action"] for r in searches} == {"search"}
    assert admin.call("admin_access_log", p_email="nobody.at.all@example.test")["rows"] == []


def test_access_log_includes_its_own_reads(as_user):
    leader = as_user("leader")
    leader.call("admin_access_log")
    rows = leader.call("admin_access_log", p_email="leader@example.test", p_action="admin", p_size=1)["rows"]
    assert rows[0]["filters"]["fn"] == "admin_access_log"


@pytest.mark.parametrize("kwargs", [
    {"p_size": 0}, {"p_action": "bogus"}, {"p_from": date(2026, 12, 2), "p_to": date(2026, 12, 1)},
    {"p_from": date(2019, 12, 31)}, {"p_email": "  "}, {"p_email": "x" * 255},
])
def test_access_log_arguments(as_user, kwargs):
    expect_error("invalid_argument", as_user("admin").call, "admin_access_log", **kwargs)


def test_access_log_cursors(as_user, world):
    admin = as_user("admin")
    expect_error("invalid_cursor", admin.call, "admin_access_log", p_cursor="not base64!")
    other_kind = as_user("admin").call("list_leads", p_size=1)["next_cursor"]
    expect_error("invalid_cursor", admin.call, "admin_access_log", p_cursor=other_kind)
    import base64
    import json
    forged = base64.b64encode(json.dumps({"kind": "access_log", "t": "yesterday-ish", "i": 5}).encode()).decode()
    expect_error("invalid_cursor", admin.call, "admin_access_log", p_cursor=forged)
    forged = base64.b64encode(json.dumps({"kind": "access_log", "t": "2026-12-01T00:00:00Z", "i": "5"}).encode())
    expect_error("invalid_cursor", admin.call, "admin_access_log", p_cursor=forged.decode())
    assert admin.call("admin_access_log", p_size=500)["rows"] is not None  # size is capped, not refused


# ---------------------------------------------------------------------------
# Users and people
# ---------------------------------------------------------------------------


def test_list_users(as_user, world):
    result = as_user("admin").call("admin_list_users")
    rows = {r["email"]: r for r in result["rows"]}
    assert result["next_cursor"] is None
    assert {u.email for u in world.users.values()} <= set(rows)
    assert list(rows) == sorted(rows)
    assert rows["pa.disabled@example.test"]["disabled"] is True
    assert rows["pa.left@example.test"]["role_now"] == "none"
    assert rows["mgr.a@example.test"]["role_now"] == "manager"
    assert rows["admin@example.test"]["role_now"] == "admin"
    named = as_user("admin").call("admin_list_users", p_q="Advisor A")["rows"]
    assert {r["email"] for r in named} == {"pa.a1@example.test", "pa.a2@example.test"}
    assert as_user("admin").call("admin_list_users", p_q="100%_")["rows"] == []


def test_list_users_pages(as_user, su):
    su.execute(
        """insert into private.app_user (user_id, email)
           select gen_random_uuid(), 'zz.page' || lpad(g::text, 3, '0') || '@example.test'
           from generate_series(1, 150) as g"""
    )
    try:
        admin = as_user("admin")
        expected = su.execute("select count(*) from private.app_user").fetchone()[0]
        first = admin.call("admin_list_users")
        assert len(first["rows"]) == 100 and first["next_cursor"]
        second = admin.call("admin_list_users", p_cursor=first["next_cursor"])
        assert second["next_cursor"] is None
        emails = [r["email"] for r in first["rows"] + second["rows"]]
        assert len(emails) == len(set(emails)) == expected and emails == sorted(emails)
        expect_error("invalid_cursor", admin.call, "admin_list_people", p_cursor=first["next_cursor"])
    finally:
        su.execute("delete from private.app_user where email like 'zz.page%'")


def test_list_people(as_user, world):
    admin = as_user("admin")
    result = admin.call("admin_list_people")
    rows = {r["person_id"]: r for r in result["rows"]}
    ids = world.person_ids
    assert set(ids.values()) <= set(rows) and result["next_cursor"] is None
    assert rows[ids["pa_a1"]]["role"] == "pa" and rows[ids["pa_a1"]]["leads"] == 5
    assert rows[ids["pa_a1"]]["manager_name"] == "Fixture Manager A"
    assert rows[ids["pa_bulk"]]["leads"] == 120
    assert rows[ids["mgr_a"]]["role"] == "manager"
    assert rows[ids["pa_left"]]["role"] == "none" and rows[ids["pa_left"]]["is_active"] is False
    assert rows[ids["pa_disabled"]]["disabled"] is True and rows[ids["pa_disabled"]]["signed_in"] is True
    names = [r["name"] for r in result["rows"]]
    assert names == sorted(names)
    assert {r["name"] for r in admin.call("admin_list_people", p_q="manager")["rows"]} == {
        "Fixture Manager A", "Fixture Manager B"}


def test_list_people_pages(as_user, su):
    su.execute(
        """insert into private.person (email, name)
           select 'zz.person' || lpad(g::text, 3, '0') || '@example.test', 'Zz Person ' || lpad(g::text, 3, '0')
           from generate_series(1, 120) as g"""
    )
    try:
        admin = as_user("admin")
        expected = su.execute("select count(*) from private.person").fetchone()[0]
        first = admin.call("admin_list_people")
        second = admin.call("admin_list_people", p_cursor=first["next_cursor"])
        assert len(first["rows"]) == 100 and second["next_cursor"] is None
        ids = [r["person_id"] for r in first["rows"] + second["rows"]]
        assert len(ids) == len(set(ids)) == expected
    finally:
        su.execute("delete from private.person where email like 'zz.person%'")


@pytest.mark.parametrize("fn", ["admin_list_users", "admin_list_people"])
@pytest.mark.parametrize("q", ["", " ", "x" * 101])
def test_list_query_arguments(as_user, fn, q):
    expect_error("invalid_argument", as_user("admin").call, fn, p_q=q)


# ---------------------------------------------------------------------------
# Work calendar
# ---------------------------------------------------------------------------


def test_list_work_days(as_user):
    setup = [
        ("update private.work_calendar set is_working_day = false, note = 'Fixture holiday' where day = '2026-12-25'",
         []),
        ("update private.work_calendar set is_working_day = true where day = '2026-12-12'", []),
    ]
    result = as_user("admin").call("admin_list_work_days", rollback=True, setup=setup,
                                   p_from=date(2026, 12, 1), p_to=date(2026, 12, 31))
    assert result["from"] == "2026-12-01" and result["to"] == "2026-12-31"
    assert result["days"] == [
        {"day": "2026-12-12", "is_working_day": True, "weekday_default": False, "note": None},
        {"day": "2026-12-25", "is_working_day": False, "weekday_default": True, "note": "Fixture holiday"},
    ]
    default = as_user("admin").call("admin_list_work_days")
    assert default["from"] == "2026-11-02" and default["to"] == "2027-12-02"


@pytest.mark.parametrize(("start", "end"), [(date(2026, 12, 2), date(2026, 12, 1)),
                                            (date(2026, 1, 1), date(2029, 1, 31)),
                                            (date(2019, 1, 1), date(2019, 2, 1))])
def test_list_work_days_arguments(as_user, start, end):
    expect_error("invalid_argument", as_user("admin").call, "admin_list_work_days", p_from=start, p_to=end)


# ---------------------------------------------------------------------------
# Ops
# ---------------------------------------------------------------------------

OPS_SETUP = [
    ("delete from private.sync_run", []),
    ("delete from private.analysis_job", []),
    ("delete from private.transcript_seen", []),
    ("""insert into private.sync_run (lane, started_at, finished_at, status, rows, error) values
        ('facts', now() - interval '70 minutes', now() - interval '65 minutes', 'ok', '{"leads": 3}', null),
        ('facts', now() - interval '10 minutes', now() - interval '9 minutes', 'failed', '{}', 'Fixture failure'),
        ('analysis', now() - interval '2 minutes', null, 'running', '{}', null)""", []),
    ("""insert into private.sync_state (lane, source, watermark, detail) values
        ('analysis', 'codex_health', now() - interval '5 minutes', '{"status": "ok"}')
        on conflict (lane, source) do update set watermark = excluded.watermark, detail = excluded.detail""", []),
    ("""insert into private.transcript_seen (call_id, transcript_id, first_seen_at, state, reason, closed_at) values
        ('C-T-A1-001-1', 't1', now() - interval '3 hours', 'job_created', null, null),
        ('C-T-A1-001-2', 't2', now() - interval '3 hours', 'job_created', null, null),
        ('C-ops-3', 't3', now() - interval '1 hour', 'pending_lead', null, null),
        ('C-ops-4', 't4', now() - interval '5 hours', 'closed', 'not_india_or_unknown', now() - interval '1 hour')""",
     []),
    ("""insert into private.analysis_job (call_id, transcript_id, lead_id, priority, state, attempts, last_error,
            created_at, finished_at, lease_until) values
        ('C-T-A1-001-1', 't1', 'T-A1-001', 1, 'done', 1, null, now() - interval '3 hours', now() - interval '2 hours',
         null),
        ('C-T-A1-001-2', 't2', 'T-A1-001', 2, 'failed', 3, 'Fixture error', now() - interval '3 hours',
         now() - interval '1 hour', null),
        ('C-ops-5', 't5', null, 3, 'delayed', 0, null, now() - interval '30 minutes', null, null),
        ('C-ops-6', 't6', null, 1, 'queued', 0, null, now() - interval '3 hours', null, null),
        ('C-ops-7', 't7', null, 1, 'running', 1, null, now() - interval '1 minute', null, now() + interval '4 minutes')
     """, []),
]


def flag(value: str):
    return ("insert into private.app_flag (name, value) values ('codex_paused_until', %s::jsonb) "
            "on conflict (name) do update set value = excluded.value", [value])


def test_ops_status(as_user):
    ops = as_user("admin").call("admin_ops_status", rollback=True, setup=[*OPS_SETUP, flag("null")])
    lanes = {x["lane"]: x for x in ops["lanes"]}
    assert lanes["facts"]["last_status"] == "failed" and 64 <= lanes["facts"]["age_minutes"] <= 66
    assert lanes["analysis"]["running"] is True and lanes["housekeeping"]["last_ok_at"] is None
    assert [r["status"] for r in ops["runs"]] == ["running", "failed", "ok"]
    assert ops["runs"][1]["error"] == "Fixture failure"
    assert ops["model"]["paused"] is False and ops["model"]["paused_until"] is None
    assert ops["model"]["health"]["detail"] == {"status": "ok"}
    assert ops["queue"]["by_state"] == {"queued": 1, "running": 1, "delayed": 1, "done": 1, "failed": 1,
                                        "skipped": 0}
    assert ops["queue"]["waiting_over_2h"] == 1 and ops["queue"]["done_last_24h"] == 1
    assert ops["queue"]["by_priority_waiting"] == {"1": 1, "2": 0, "3": 1}
    assert [j["call_id"] for j in ops["failed_jobs"]] == ["C-T-A1-001-2"]
    assert ops["transcripts"]["by_state"]["pending_lead"] == 1
    assert ops["transcripts"]["closed_last_24h"] == [{"reason": "not_india_or_unknown", "n": 1}]
    assert len(ops["daily"]) == 7 and ops["daily"][0]["day"] == ops["today"]
    assert set(ops["calls"]) == {"logged", "waiting_transcript", "analysing", "ready", "no_transcript",
                                 "not_eligible", "failed"}


@pytest.mark.parametrize(("value", "paused", "until"), [
    ('"2099-01-01T00:00:00+00:00"', True, True), ('"2000-01-01T00:00:00+00:00"', False, True),
    ('"not a time"', True, False), ("true", True, False), ("null", False, False),
])
def test_ops_reads_the_pause_flag_as_the_worker_does(as_user, value, paused, until):
    ops = as_user("admin").call("admin_ops_status", rollback=True, setup=[flag(value)])
    assert ops["model"]["paused"] is paused
    assert (ops["model"]["paused_until"] is not None) is until


def test_resume_queue(as_user, su):
    for statement, params in [*OPS_SETUP, flag('"2099-01-01T00:00:00+00:00"')]:
        su.execute(statement, params)
    try:
        result = as_user("admin").call("admin_resume_queue")
        assert result["released"] == 1 and result["was_paused_until"] == "2099-01-01T00:00:00+00:00"
        assert su.execute("select value from private.app_flag where name = 'codex_paused_until'").fetchone()[0] is None
        assert su.execute("select state from private.analysis_job where call_id = 'C-ops-5'").fetchone()[0] == "queued"
    finally:
        for table in ("sync_run", "analysis_job", "transcript_seen"):
            su.execute(f"delete from private.{table}")
        su.execute("delete from private.sync_state where source = 'codex_health'")


# ---------------------------------------------------------------------------
# Maintenance and scope
# ---------------------------------------------------------------------------

WRITES = [
    ("admin_save_program_fact", {"p_topic": "fee_plan", "p_text": "x"}),
    ("admin_set_program_fact_state", {"p_fact_id": FACT_DRAFT, "p_action": "approve"}),
    ("admin_save_playbook_snippet", {"p_pid": "P01", "p_trigger_kind": "objection", "p_trigger_code": "OBJ_C01",
                                     "p_text": "x"}),
    ("admin_set_playbook_snippet_state", {"p_snippet_id": SNIPPET_DRAFT, "p_action": "approve"}),
    ("admin_resume_queue", {}),
]
READS = ["me", "lead_filter_options", "home_breakdown", "personas", "admin_list_program_facts",
         "admin_list_playbook_snippets", "admin_access_log", "admin_list_users", "admin_list_people",
         "admin_list_work_days", "admin_ops_status"]
MAINTENANCE = [("update private.app_flag set value = 'true' where name = 'maintenance'", [])]


@pytest.mark.parametrize(("fn", "kwargs"), WRITES)
def test_maintenance_blocks_new_writes(as_user, fn, kwargs):
    expect_error("maintenance", as_user("admin").call, fn, rollback=True, setup=MAINTENANCE, **kwargs)


@pytest.mark.parametrize("fn", READS)
def test_maintenance_leaves_new_reads(as_user, fn):
    assert as_user("admin").call(fn, rollback=True, setup=MAINTENANCE) is not None


def test_a_manager_never_sees_another_teams_people(as_user, world):
    north = {world.person_ids[k] for k in ("pa_a1", "pa_a2", "mgr_a", "pa_left", "pa_disabled")}
    for fn in ("lead_filter_options", "home_breakdown"):
        result = as_user("mgr_b").call(fn)
        people = result["pas"] if fn == "lead_filter_options" else result["by_owner"]
        assert not ({p["person_id"] for p in people} & north)
    solo = as_user("pa_solo").call("home_breakdown")
    assert solo["by_owner"] is None


def test_new_functions_hide_removed_leads(as_user, world):
    setup = [("update private.lead set removed_at = now() where left(lead_id, 5) = 'T-A1-'", [])]
    pa = as_user("pa_a1")
    assert pa.call("me", rollback=True, setup=setup)["leads_in_scope"] == 0
    assert pa.call("lead_filter_options", rollback=True, setup=setup)["total"] == 0
    assert pa.call("home_breakdown", rollback=True, setup=setup)["persona_mix"] == []


# ---------------------------------------------------------------------------
# The migration on its own: down and up again
# ---------------------------------------------------------------------------


def test_this_migration_down_and_up(server):
    name = f"hub_test_{os.getpid()}_m0700"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        # up to and including this migration only: a later migration's rate actions or flags
        # would not fit the checks this down file restores
        ups = pgtest.migration_files()
        pgtest.apply_files(url, ups[: [p.name for p in ups].index(MIGRATION) + 1])
        down = next(p for p in pgtest.down_files() if p.name == MIGRATION)
        up = next(p for p in ups if p.name == MIGRATION)

        def state(conn: psycopg.Connection) -> dict:
            return {
                "me": conn.execute("select to_regprocedure('api.me()') is not null").fetchone()[0],
                "taxonomy": conn.execute("select to_regclass('app.taxonomy_label') is not null").fetchone()[0],
                "open_lead_has_exchanges": "'exchanges'" in conn.execute(
                    "select prosrc from pg_proc where oid = 'api.open_lead(text)'::regprocedure").fetchone()[0],
                "persona_cols": conn.execute(
                    "select count(*) from information_schema.columns where table_schema = 'app' "
                    "and table_name = 'persona'").fetchone()[0],
                "view_cols": conn.execute(
                    "select count(*) from information_schema.columns where table_schema = 'worker' "
                    "and table_name = 'persona'").fetchone()[0],
                "limits": sorted(r[0] for r in conn.execute("select action from private.rate_limit").fetchall()),
                "fact_policy": conn.execute(
                    "select qual from pg_policies where tablename = 'program_fact'").fetchone()[0],
                "worker_select": conn.execute(
                    "select has_table_privilege('hub_worker', 'worker.persona', 'select')").fetchone()[0],
                "tsv_expr": conn.execute(
                    "select pg_get_expr(d.adbin, d.adrelid) from pg_attrdef d join pg_attribute a"
                    " on a.attrelid = d.adrelid and a.attnum = d.adnum"
                    " where d.adrelid = 'private.lead_insight'::regclass and a.attname = 'search_tsv'").fetchone()[0],
                "insight_view_ok": conn.execute(
                    "select has_table_privilege('hub_worker', 'worker.lead_insight', 'insert')").fetchone()[0],
            }

        with psycopg.connect(url, autocommit=True) as conn:
            after_up = state(conn)
            pgtest.apply_files(url, [down])
            after_down = state(conn)
            pgtest.apply_files(url, [up])
            again = state(conn)
        assert after_up["me"] and after_up["taxonomy"] and after_up["open_lead_has_exchanges"]
        assert "approved_at" in after_up["fact_policy"]
        assert after_up["persona_cols"] == after_up["view_cols"] == after_down["persona_cols"] + 4
        assert not after_down["me"] and not after_down["taxonomy"] and not after_down["open_lead_has_exchanges"]
        assert "approved_at" not in after_down["fact_policy"]
        assert "story" in after_up["tsv_expr"] and "story" not in after_down["tsv_expr"]
        assert after_up["insight_view_ok"] and after_down["insight_view_ok"]
        assert after_down["view_cols"] == after_down["persona_cols"] and after_down["worker_select"]
        assert after_down["limits"] == sorted(["list", "search", "home", "open", "calls", "mark", "fresh", "admin"])
        assert again == after_up
    finally:
        pgtest.drop_database(server, name)

