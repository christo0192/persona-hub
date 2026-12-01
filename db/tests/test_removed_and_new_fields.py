"""A lead the facts sync removed (removed_at set) is gone from every api function for every role,
leadership and admin included; the group code INSUF is a valid persona everywhere; the lead page
gets the item fields `what` and `source`."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from helpers import Api, expect_error, list_all

REMOVED = "T-A1-002"  # owner pa_a1, manager mgr_a; has calls, activity, items and an open promise
ROLES = ["pa_a1", "mgr_a", "leader", "admin"]


@pytest.fixture
def removed(su, world) -> Iterator[str]:
    assert REMOVED in world.calls and REMOVED in world.open_promise
    su.execute("update private.lead set removed_at = now() where lead_id = %s", [REMOVED])
    try:
        yield REMOVED
    finally:
        su.execute("update private.lead set removed_at = null where lead_id = %s", [REMOVED])


def _search_ids(api: Api, q: str) -> set[str]:
    found: set[str] = set()
    cursor = None
    while True:
        page = api.call("search_leads", p_q=q, p_cursor=cursor)
        found |= {r["lead_id"] for r in page["rows"]}
        cursor = page["next_cursor"]
        if cursor is None:
            return found


def _recent_call_ids(api: Api) -> set[str]:
    seen: set[str] = set()
    cursor = None
    while True:
        page = api.call("recent_calls", p_cursor=cursor)
        seen |= {r["call_id"] for r in page["rows"]}
        cursor = page["next_cursor"]
        if cursor is None:
            return seen


@pytest.mark.parametrize("key", ROLES)
def test_lead_is_visible_before_removal(as_user, world, key):
    assert REMOVED in world.scope[key]
    api = as_user(key)
    assert REMOVED in {r["lead_id"] for r in list_all(api)}
    assert api.call("open_lead", p_lead_id=REMOVED)["lead"]["lead_id"] == REMOVED


@pytest.mark.parametrize("key", ROLES)
def test_removed_lead_is_absent_everywhere(as_user, world, removed, key):
    api = as_user(key)
    expected_scope = world.scope[key] - {removed}

    listed = {r["lead_id"] for r in list_all(api)}
    assert removed not in listed
    assert listed == expected_scope
    assert api.call("list_leads", p_filters={})["total"] == len(expected_scope)

    assert removed not in _search_ids(api, removed)
    assert removed not in _search_ids(api, "commonword")

    assert api.call("home_counts")["in_scope"] == len(expected_scope)

    expect_error("not_found", api.call, "open_lead", p_lead_id=removed)
    expect_error("not_found", api.call, "lead_activity", p_lead_id=removed)

    calls = set(world.calls[removed])
    assert not (_recent_call_ids(api) & calls)
    for call_id in calls:
        expect_error("not_found", api.call, "call_card", p_call_id=call_id)

    expect_error("not_found", api.call, "mark_promise", rollback=True,
                 p_lead_id=removed, p_promise_key=world.open_promise[removed], p_mark="sent")


def test_removed_lead_cannot_be_marked_even_by_its_owner(as_user, su, world, removed):
    for key in ("pa_a1", "mgr_a"):
        expect_error("not_found", as_user(key).call, "mark_promise",
                     p_lead_id=removed, p_promise_key=world.open_promise[removed], p_mark="sent")
    assert su.execute("select count(*) from private.promise_mark where lead_id = %s", [removed]).fetchone()[0] == 0


def test_removed_lead_is_not_logged_as_opened(as_user, su, removed):
    before = su.execute("select count(*) from private.access_log where lead_id = %s", [removed]).fetchone()[0]
    expect_error("not_found", as_user("admin").call, "open_lead", p_lead_id=removed)
    after = su.execute("select count(*) from private.access_log where lead_id = %s", [removed]).fetchone()[0]
    assert after == before


# ---------------------------------------------------------------------------
# Group code INSUF
# ---------------------------------------------------------------------------


@pytest.fixture
def insuf_lead(su) -> Iterator[str]:
    lead_id = "T-A1-003"
    old = su.execute("select persona_code from private.lead_persona where lead_id = %s", [lead_id]).fetchone()[0]
    su.execute("update private.lead_persona set persona_code = 'INSUF' where lead_id = %s", [lead_id])
    try:
        yield lead_id
    finally:
        su.execute("update private.lead_persona set persona_code = %s where lead_id = %s", [old, lead_id])


def test_insuf_is_a_valid_persona_filter(as_user, insuf_lead):
    rows = list_all(as_user("pa_a1"), filters={"personas": ["INSUF"]})
    assert [r["lead_id"] for r in rows] == [insuf_lead]
    assert rows[0]["persona_code"] == "INSUF"
    mixed = list_all(as_user("leader"), filters={"personas": ["INSUF", "PROV", "P01"]})
    assert insuf_lead in {r["lead_id"] for r in mixed}


@pytest.mark.parametrize("value", ["INSUFF", "insuf", "INS", "P1"])
def test_other_group_like_codes_are_refused(as_user, value):
    expect_error("invalid_filter", as_user("pa_a1").call, "list_leads", p_filters={"personas": [value]})


@pytest.mark.parametrize(
    ("statement", "params"),
    [
        ("update private.lead_persona set persona_code = 'INSUF' where lead_id = %s", ["T-A1-004"]),
        ("update private.call_analysis set persona_before = 'INSUF', persona_after = 'INSUF'"
         " where lead_id = %s", ["T-A1-004"]),
        ("insert into private.objection_exchange (exchange_id, lead_id, persona_code, objection_theme)"
         " values ('x-insuf', %s, 'INSUF', 'OBJ_C01')", ["T-A1-004"]),
    ],
)
def test_insuf_is_accepted_by_every_persona_check(su, statement, params):
    with su.transaction(force_rollback=True):
        su.execute(statement, params)


def test_unknown_group_code_is_refused_by_the_table(su):
    import psycopg

    with pytest.raises(psycopg.errors.CheckViolation), su.transaction(force_rollback=True):
        su.execute("update private.lead_persona set persona_code = 'NOPE' where lead_id = 'T-A1-004'")


# ---------------------------------------------------------------------------
# Item fields and the other schema additions
# ---------------------------------------------------------------------------


def test_open_lead_returns_what_and_source(as_user, su):
    lead_id = "T-A1-004"
    with su.transaction():
        su.execute(
            """insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind, category, quote,
                   minute, is_primary, method, what, source, detail)
               values ('T-A1-004-q1', %s, %s, now(), 'question', null, 'Synthetic question quote', 3.4,
                       false, 'fixture', 'asks about the schedule', 'advisor_turn', '{"speaker": "advisor"}')""",
            [lead_id, f"C-{lead_id}-1"],
        )
    try:
        items = {i["item_id"]: i for i in as_user("pa_a1").call("open_lead", p_lead_id=lead_id)["items"]}
        q = items["T-A1-004-q1"]
        assert q["what"] == "asks about the schedule"
        assert q["source"] == "advisor_turn"
        assert q["category"] is None
        assert float(q["minute"]) == 3.4
        stated = items[f"{lead_id}-p1"]
        assert stated["source"] == "stated" and "what" in stated
        # an item with no category does not add a null theme to the list row
        row = next(r for r in list_all(as_user("pa_a1")) if r["lead_id"] == lead_id)
        assert None not in row["objection_themes"]
    finally:
        su.execute("delete from private.lead_item where item_id = 'T-A1-004-q1'")


@pytest.mark.parametrize(
    "statement",
    [
        "update private.lead_item set source = 'other' where lead_id = 'T-A1-004'",
        "update private.lead_item set minute = -1 where lead_id = 'T-A1-004'",
        "update private.lead_item set detail = '[]'::jsonb where lead_id = 'T-A1-004'",
        "update private.call set analysis_state = 'whatever' where lead_id = 'T-A1-004'",
        "update private.activity_event set kind = 'whatever' where lead_id = 'T-A1-004'",
    ],
)
def test_new_columns_keep_their_checks(su, statement):
    import psycopg

    with pytest.raises(psycopg.errors.CheckViolation), su.transaction(force_rollback=True):
        su.execute(statement)


def test_new_values_are_accepted(su):
    with su.transaction(force_rollback=True):
        su.execute("update private.call set analysis_state = 'not_eligible' where lead_id = 'T-A1-004'")
        su.execute("update private.activity_event set kind = 'persona_change' where lead_id = 'T-A1-004'")
        su.execute("update private.promise set minute = 12.5 where lead_id = 'T-A1-004'")
        assert su.execute(
            "select minute from private.promise where lead_id = 'T-A1-004'").fetchone()[0] == pytest.approx(12.5)


def test_admin_unmatched_owners_leaves_removed_leads_out(as_user, su, world):
    """The Admin page's lists count only leads that are still in the app."""
    unmatched = sorted(lead for lead, facts in world.leads.items() if facts["owner"] is None)
    solo = sorted(lead for lead, facts in world.leads.items() if facts["owner"] == "pa_solo")
    assert len(unmatched) == 3 and len(solo) == 2

    def counts() -> tuple[int, int]:
        out = as_user("admin").call("admin_unmatched_owners")
        u = sum(r["leads"] for r in out["unmatched"])
        s = next(r["leads"] for r in out["no_manager"] if r["person_id"] == world.person_ids["pa_solo"])
        return u, s

    assert counts() == (3, 2)
    gone = [unmatched[0], solo[0]]
    su.execute("update private.lead set removed_at = now() where lead_id = any(%s)", [gone])
    try:
        assert counts() == (2, 1)
        su.execute("update private.lead set removed_at = now() where lead_id = any(%s)", [solo])
        out = as_user("admin").call("admin_unmatched_owners")
        assert world.person_ids["pa_solo"] not in {r["person_id"] for r in out["no_manager"]}
    finally:
        su.execute("update private.lead set removed_at = null where lead_id = any(%s)", [unmatched + solo])

