"""Lead scope through every function: a PA sees only own leads, a manager only direct
reports' leads (and own), leads with no matched owner are leadership and admin only."""

from __future__ import annotations

import pytest

from helpers import expect_error, list_all

SCOPED_USERS = ["pa_a1", "pa_a2", "pa_b1", "pa_solo", "pa_bulk", "mgr_a", "mgr_b", "mgr_top", "leader", "admin"]


def test_expected_scope_shapes(world):
    # Guard the fixture itself so a fixture change cannot hollow out the scope tests.
    assert len(world.scope["pa_a1"]) == 5
    assert len(world.scope["mgr_a"]) == 5 + 4 + 1 + 1  # A1, A2, own lead, the inactive PA's lead
    assert world.scope["mgr_top"] == {"T-MA-001"}  # second level sees only direct reports' leads
    assert world.scope["leader"] == world.all_leads
    unmatched = {lead for lead, facts in world.leads.items() if facts["owner"] is None}
    assert len(unmatched) == 3
    for key in ("pa_a1", "pa_solo", "mgr_a", "mgr_b", "mgr_top"):
        assert not (world.scope[key] & unmatched)


@pytest.mark.parametrize("key", SCOPED_USERS)
def test_list_leads_returns_exactly_the_scope(as_user, world, key):
    rows = list_all(as_user(key))
    ids = [r["lead_id"] for r in rows]
    assert len(ids) == len(set(ids))
    assert set(ids) == world.scope[key]


@pytest.mark.parametrize("key", SCOPED_USERS)
def test_home_counts_match_the_scope(as_user, world, key):
    counts = as_user(key).call("home_counts")
    assert counts["in_scope"] == len(world.scope[key])


@pytest.mark.parametrize("key", SCOPED_USERS)
def test_search_returns_only_scope(as_user, world, key):
    api = as_user(key)
    found: set[str] = set()
    cursor = None
    while True:
        page = api.call("search_leads", p_q="commonword", p_cursor=cursor)
        found |= {r["lead_id"] for r in page["rows"]}
        cursor = page["next_cursor"]
        if cursor is None:
            break
    with_insight = {lead for lead, facts in world.leads.items() if facts["group"] != "BULK"}
    assert found == world.scope[key] & with_insight


@pytest.mark.parametrize("key", ["pa_a1", "pa_b1", "mgr_a", "mgr_top"])
def test_search_by_lead_id_does_not_cross_scope(as_user, world, key):
    api = as_user(key)
    for lead_id in sorted(world.all_leads - world.scope[key])[:10]:
        page = api.call("search_leads", p_q=lead_id)
        assert lead_id not in {r["lead_id"] for r in page["rows"]}
    # a word that exists only on another team's leads
    page = api.call("search_leads", p_q="kiwiword")
    b1 = {lead for lead, facts in world.leads.items() if facts["group"] == "B1"}
    assert {r["lead_id"] for r in page["rows"]} == world.scope[key] & b1


@pytest.mark.parametrize("key", SCOPED_USERS)
def test_open_lead_only_in_scope(as_user, world, key):
    api = as_user(key)
    small = {lead for lead, facts in world.leads.items() if facts["group"] != "BULK"}
    for lead_id in sorted(small | set(sorted(world.all_leads)[:5])):
        if lead_id in world.scope[key]:
            card = api.call("open_lead", p_lead_id=lead_id)
            assert card["lead"]["lead_id"] == lead_id
        else:
            expect_error("not_found", api.call, "open_lead", p_lead_id=lead_id)


def test_open_lead_unknown_and_foreign_look_the_same(as_user):
    api = as_user("pa_a1")
    a = expect_error("not_found", api.call, "open_lead", p_lead_id="T-B1-001")
    b = expect_error("not_found", api.call, "open_lead", p_lead_id="NO-SUCH-LEAD")
    assert a.sqlstate == b.sqlstate == "P0002"


@pytest.mark.parametrize("key", ["pa_a1", "pa_b1", "pa_solo", "mgr_a", "mgr_b", "mgr_top"])
def test_activity_call_card_and_promise_marking_refuse_other_leads(as_user, world, key):
    api = as_user(key)
    for lead_id, call_ids in world.calls.items():
        inside = lead_id in world.scope[key]
        if inside:
            assert api.call("lead_activity", p_lead_id=lead_id)["rows"] is not None
            assert api.call("call_card", p_call_id=call_ids[0])["call"]["lead_id"] == lead_id
        else:
            expect_error("not_found", api.call, "lead_activity", p_lead_id=lead_id)
            expect_error("not_found", api.call, "call_card", p_call_id=call_ids[0])
            if lead_id in world.open_promise:
                expect_error("not_found", api.call, "mark_promise", rollback=True,
                             p_lead_id=lead_id, p_promise_key=world.open_promise[lead_id], p_mark="sent")


def test_activity_cursor_cannot_be_moved_to_another_lead(as_user, world):
    leader = as_user("leader")
    page = leader.call("lead_activity", p_lead_id="T-A1-001")
    assert page["next_cursor"]
    # A cursor minted for one lead is refused for another, even an in-scope one.
    expect_error("invalid_cursor", leader.call, "lead_activity", p_lead_id="T-A1-002", p_cursor=page["next_cursor"])


@pytest.mark.parametrize("key", SCOPED_USERS)
def test_recent_calls_only_in_scope(as_user, world, key):
    api = as_user(key)
    seen: list[str] = []
    cursor = None
    while True:
        page = api.call("recent_calls", p_cursor=cursor)
        seen.extend(r["call_id"] for r in page["rows"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    expected = {c for lead, calls in world.calls.items() if lead in world.scope[key] for c in calls}
    assert len(seen) == len(set(seen))
    assert set(seen) == expected


def test_mark_promise_owner_and_manager_only(as_user, world):
    lead_id = "T-A1-002"
    key = world.open_promise[lead_id]
    # owner
    assert as_user("pa_a1").call("mark_promise", rollback=True, p_lead_id=lead_id, p_promise_key=key,
                                 p_mark="sent")["ok"]
    # owner's manager
    assert as_user("mgr_a").call("mark_promise", rollback=True, p_lead_id=lead_id, p_promise_key=key,
                                 p_mark="not_needed")["ok"]
    # leadership sees the lead but neither owns nor manages it
    expect_error("not_authorised", as_user("leader").call, "mark_promise", rollback=True,
                 p_lead_id=lead_id, p_promise_key=key, p_mark="sent")
    # second-level manager does not see it at all
    expect_error("not_found", as_user("mgr_top").call, "mark_promise", rollback=True,
                 p_lead_id=lead_id, p_promise_key=key, p_mark="sent")


def test_marked_promise_leaves_the_due_list(as_user, su, world):
    lead_id = "T-A1-002"
    api = as_user("pa_a1")
    before = api.call("open_lead", p_lead_id=lead_id)
    assert before["state"]["promise_due"] is not None
    api.call("mark_promise", p_lead_id=lead_id, p_promise_key=world.open_promise[lead_id], p_mark="sent")
    after = api.call("open_lead", p_lead_id=lead_id)
    assert after["state"]["promise_due"] is None
    marks = [p["mark"] for p in after["promises"]]
    assert marks == ["sent"]
    assert su.execute("select count(*) from private.promise_mark").fetchone()[0] == 1
