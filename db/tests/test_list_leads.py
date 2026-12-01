"""list_leads: filters as typed variables, fixed sorts with keyset cursors, page size cap.
Also cursor validation for search_leads, recent_calls and lead_activity."""

from __future__ import annotations

import base64
import json

import pytest

from helpers import ApiError, expect_error, list_all

SORTS = ["priority", "last_call", "entry_date", "lead_id"]


def b64(obj) -> str:
    raw = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
    return base64.b64encode(raw).decode()


@pytest.mark.parametrize("sort", SORTS)
@pytest.mark.parametrize("key", ["leader", "mgr_a"])
@pytest.mark.parametrize("size", [1, 3, 7, 100])
def test_keyset_pagination_returns_every_row_once(as_user, world, sort, key, size):
    api = as_user(key)
    reference = list_all(api, sort=sort, size=100)
    paged = list_all(api, sort=sort, size=size)
    ref_ids = [r["lead_id"] for r in reference]
    ids = [r["lead_id"] for r in paged]
    assert ids == ref_ids, "pages must concatenate to the same order"
    assert len(ids) == len(set(ids)) == len(world.scope[key])


def sort_key(sort: str, row: dict):
    if sort == "priority":
        ranks = {"overdue": 0, "due_today": 0.5, "ready_to_enrol": 1, "promise_open": 2, "first_call": 2.5,
                 "followup_due": 3, "going_quiet": 4, "on_track": 5, "waiting": 6, "not_interested": 8,
                 "enrolled": 9, "other_status": 10}
        return (ranks[row["todo_state"]], row["lead_id"])
    if sort == "last_call":
        return (0 if row["last_call_at"] is None else 1, row["last_call_at"] or "", row["lead_id"])
    if sort == "entry_date":
        return (0 if row["entry_date"] is None else 1, row["entry_date"] or "", row["lead_id"])
    return (row["lead_id"],)


@pytest.mark.parametrize("sort", SORTS)
def test_sort_orders(as_user, sort):
    rows = list_all(as_user("leader"), sort=sort, size=100)
    if sort in ("last_call", "entry_date"):
        # newest first, missing values last, ties by lead id ascending
        field = "last_call_at" if sort == "last_call" else "entry_date"
        present = [r for r in rows if r[field] is not None]
        missing = [r for r in rows if r[field] is None]
        assert rows == present + missing
        assert [r["lead_id"] for r in missing] == sorted(r["lead_id"] for r in missing)
        for a, b in zip(present, present[1:], strict=False):
            assert a[field] > b[field] or (a[field] == b[field] and a["lead_id"] < b["lead_id"])
    else:
        assert rows == sorted(rows, key=lambda r: sort_key(sort, r))


def test_page_size_is_capped(as_user, world):
    api = as_user("leader")
    assert len(world.scope["leader"]) > 100
    page = api.call("list_leads", p_size=1000)
    assert len(page["rows"]) == 100
    assert page["next_cursor"] is not None
    assert page["total"] == len(world.scope["leader"])
    default = api.call("list_leads")
    assert len(default["rows"]) == 50
    expect_error("invalid_argument", api.call, "list_leads", p_size=0)
    expect_error("invalid_argument", api.call, "list_leads", p_size=-5)


@pytest.mark.parametrize(
    "filters",
    [
        {"nope": 1},
        {"buckets": ["dcd"], "owner": 3},
        {"Buckets": ["dcd"]},
        {"buckets": "dcd"},
        {"buckets": ["xyz"]},
        {"buckets": [1]},
        {"statuses": [None]},
        {"stages": ["promised"]},
        {"todo": "tomorrow"},
        {"todo": ["today"]},
        {"personas": ["P1"]},
        {"personas": ["P01; drop table private.lead"]},
        {"enrolled": "yes"},
        {"prior_customer": 1},
        {"pa": "12"},
        {"pa": 1.5},
        {"pa": -1},
        {"pod": ["Pod North"]},
        {"pod": "x" * 101},
        {"buckets": ["dcd"] * 201},
    ],
)
def test_bad_filters_raise(as_user, filters):
    expect_error("invalid_filter", as_user("leader").call, "list_leads", p_filters=filters)


def test_filters_must_be_an_object(as_user):
    expect_error("invalid_filter", as_user("leader").call, "list_leads", p_filters=["buckets"])


def test_invalid_sort_raises(as_user):
    expect_error("invalid_sort", as_user("leader").call, "list_leads", p_sort="lead_id; select 1")


def test_filters_narrow_correctly(as_user, world):
    api = as_user("leader")
    everything = list_all(api)
    for bucket in ("dcd", "fu", "int", "ni", "other"):
        rows = list_all(api, {"buckets": [bucket]})
        assert {r["lead_id"] for r in rows} == {
            lead for lead, facts in world.leads.items() if facts["bucket"] == bucket}
    assert list_all(api, {"buckets": []}) == []

    pa = world.person_ids["pa_a2"]
    rows = list_all(api, {"pa": pa})
    assert {r["lead_id"] for r in rows} == {lead for lead, f in world.leads.items() if f["owner"] == "pa_a2"}

    rows = list_all(api, {"pod": "Pod North"})
    assert rows and all(r["pod"] == "Pod North" for r in rows)

    rows = list_all(api, {"personas": ["PROV"]})
    assert rows and all(r["persona_code"] == "PROV" for r in rows)

    for flag in (True, False):
        rows = list_all(api, {"enrolled": flag})
        assert rows and all(r["enrolled"] is flag for r in rows)
        rows = list_all(api, {"prior_customer": flag})
        assert rows and all(r["prior_customer"] is flag for r in rows)

    states = {r["todo_state"] for r in everything}
    for state in states:
        rows = list_all(api, {"stages": [state]})
        assert {r["lead_id"] for r in rows} == {r["lead_id"] for r in everything if r["todo_state"] == state}

    today = list_all(api, {"todo": "today"})
    assert {r["lead_id"] for r in today} == {r["lead_id"] for r in everything if r["todo_reason"]}
    promise = list_all(api, {"todo": "promise"})
    assert {r["lead_id"] for r in promise} == {
        r["lead_id"] for r in everything if r["promise_state"] in ("overdue", "due_today")}

    statuses = list_all(api, {"statuses": ["Synthetic status ni"]})
    assert {r["lead_id"] for r in statuses} == {lead for lead, f in world.leads.items() if f["bucket"] == "ni"}


def test_filters_never_widen_scope(as_user, world):
    api = as_user("pa_a1")
    other_pa = world.person_ids["pa_b1"]
    assert list_all(api, {"pa": other_pa}) == []
    assert {r["lead_id"] for r in list_all(api, {"pod": "Pod South"})} <= world.scope["pa_a1"]


def test_list_row_has_the_list_columns(as_user):
    row = as_user("leader").call("list_leads", p_filters={"pa": None}, p_sort="lead_id", p_size=1)["rows"][0]
    expected = {
        "lead_id", "persona_code", "persona_suggested", "enrolled", "prior_customer", "lead_status",
        "status_bucket", "stage", "calls", "connected_calls", "role_domain", "experience_band", "city",
        "owner_person_id", "owner_name", "entry_date", "sale_date", "first_call_at", "last_call_at",
        "last_connected_at", "channel", "course", "pod", "objection_count", "objection_themes",
        "open_promises", "promise_due", "promise_state", "followup_on", "todo_state", "todo_reason",
    }
    assert set(row) == expected


def malformed_cursors(kind: str):
    return [
        "!!!",
        "a" * 2000,
        b64(b"not json"),
        b64(b"\xff\xfe"),
        b64([1, 2, 3]),
        b64({"kind": "something_else", "k": 0, "id": "T-A1-001"}),
        b64({"kind": kind, "k": "zero", "id": "T-A1-001"}),
        b64({"kind": kind, "k": 0, "id": "T-A1-001'; --"}),
        b64({"kind": kind, "k": 0}),
        b64({"kind": kind, "t": "not a time", "i": "C-1", "s": "salesforce", "lead": "T-A1-001"}),
        b64({"kind": kind, "t": 5, "i": "C-1"}),
    ]


@pytest.mark.parametrize("cursor", malformed_cursors("list:priority"))
def test_list_rejects_malformed_cursors(as_user, cursor):
    expect_error("invalid_cursor", as_user("leader").call, "list_leads", p_cursor=cursor)


def test_cursor_from_another_sort_is_rejected(as_user):
    api = as_user("leader")
    cursor = api.call("list_leads", p_sort="lead_id", p_size=1)["next_cursor"]
    assert cursor
    expect_error("invalid_cursor", api.call, "list_leads", p_sort="priority", p_cursor=cursor)
    # and a list cursor is not a search cursor
    expect_error("invalid_cursor", api.call, "search_leads", p_q="commonword", p_cursor=cursor)


@pytest.mark.parametrize("cursor", malformed_cursors("search"))
def test_search_rejects_malformed_cursors(as_user, cursor):
    expect_error("invalid_cursor", as_user("leader").call, "search_leads", p_q="commonword", p_cursor=cursor)


@pytest.mark.parametrize("cursor", malformed_cursors("calls"))
def test_recent_calls_rejects_malformed_cursors(as_user, cursor):
    expect_error("invalid_cursor", as_user("leader").call, "recent_calls", p_cursor=cursor)


@pytest.mark.parametrize("cursor", malformed_cursors("activity"))
def test_activity_rejects_malformed_cursors(as_user, cursor):
    expect_error("invalid_cursor", as_user("leader").call, "lead_activity", p_lead_id="T-A1-001", p_cursor=cursor)


def test_activity_pagination_returns_every_event_once(as_user, su):
    api = as_user("pa_a1")
    first = api.call("open_lead", p_lead_id="T-A1-001")["activity"]
    events = [r["source_id"] for r in first["rows"]]
    cursor = first["next_cursor"]
    while cursor:
        page = api.call("lead_activity", p_lead_id="T-A1-001", p_cursor=cursor)
        events.extend(r["source_id"] for r in page["rows"])
        cursor = page["next_cursor"]
    expected = su.execute(
        "select source_id from private.activity_event where lead_id = 'T-A1-001' "
        "order by occurred_at desc, source desc, source_id desc"
    ).fetchall()
    assert events == [r[0] for r in expected]
    assert len(events) == len(set(events)) == 123


def test_search_argument_limits(as_user):
    api = as_user("leader")
    for q in ("", " ", "a", "x" * 101, None):
        expect_error("invalid_argument", api.call, "search_leads", p_q=q)
    # wildcard characters are matched literally
    assert api.call("search_leads", p_q="%%")["rows"] == []
    assert api.call("search_leads", p_q="__")["rows"] == []


def test_search_finds_partial_lead_id_first(as_user):
    rows = as_user("leader").call("search_leads", p_q="T-A2")["rows"]
    assert [r["lead_id"] for r in rows][:4] == ["T-A2-001", "T-A2-002", "T-A2-003", "T-A2-004"]
    assert all(r["matched"] == "lead_id" for r in rows[:4])


def test_bad_arguments_to_other_functions(as_user):
    api = as_user("leader")
    for bad in (None, "", "x" * 65, "T-A1-001'--", "T A1"):
        expect_error("invalid_argument", api.call, "open_lead", p_lead_id=bad)
        expect_error("invalid_argument", api.call, "lead_activity", p_lead_id=bad)
        expect_error("invalid_argument", api.call, "call_card", p_call_id=bad)
    pa = as_user("pa_a1")
    expect_error("invalid_argument", pa.call, "mark_promise", rollback=True,
                 p_lead_id="T-A1-002", p_promise_key="pk-T-A1-002", p_mark="done")
    expect_error("invalid_argument", pa.call, "mark_promise", rollback=True,
                 p_lead_id="T-A1-002", p_promise_key="bad key!", p_mark="sent")
    expect_error("not_found", pa.call, "mark_promise", rollback=True,
                 p_lead_id="T-A1-002", p_promise_key="pk-missing", p_mark="sent")
    with pytest.raises(ApiError):
        pa.call("mark_promise", rollback=True, p_lead_id="T-A1-002", p_promise_key=None, p_mark="sent")
