"""Every api function against every kind of caller: pa, manager, leadership, admin,
role none, inactive in HR, disabled by an admin, outside the domain, and anon."""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from helpers import FACT_DRAFT, SNIPPET_DRAFT, ApiError, World

LEAD_FUNCTIONS = ["list_leads", "search_leads", "home_counts", "open_lead", "lead_activity", "recent_calls",
                  "call_card", "mark_promise", "data_freshness",
                  "me", "lead_filter_options", "home_breakdown", "personas", "persona_page",
                  # 20261216002300_call_list
                  "call_list", "call_list_team", "lead_brief", "call_list_mark",
                  # 20261219002600_exports
                  "export_leads_start", "export_leads_page", "export_lead_start"]
ALLOWLIST_FUNCTIONS = ["admin_list_leadership", "admin_add_leadership", "admin_remove_leadership",
                       "admin_list_program_facts", "admin_save_program_fact", "admin_set_program_fact_state",
                       "admin_list_playbook_snippets", "admin_save_playbook_snippet",
                       "admin_set_playbook_snippet_state", "admin_access_log"]
ADMIN_ONLY = ["admin_set_user_disabled", "admin_unmatched_owners", "admin_add_owner_alias", "admin_set_work_day",
              "admin_list_users", "admin_list_people", "admin_list_work_days", "admin_ops_status",
              "admin_resume_queue",
              # 20261215002200_pod_teams
              "admin_teams", "admin_decide_pod", "admin_set_team_source", "admin_apply_teams"]
ALL_FUNCTIONS = LEAD_FUNCTIONS + ALLOWLIST_FUNCTIONS + ADMIN_ONLY

ACTIVE = ["pa_a1", "mgr_a", "leader", "admin"]
DENIED = ["pa_left", "pa_disabled", "nobody", "outsider"]


def lead_for(world: World, key: str) -> str:
    """An in-scope lead with calls and an open promise that the user owns or manages."""
    candidates = sorted(world.scope.get(key, set()) & set(world.open_promise)) or sorted(world.open_promise)
    return candidates[0]


def args_for(world: World, fn: str, key: str) -> dict:
    lead = lead_for(world, key if key in ACTIVE else "pa_a1")
    return {
        "list_leads": {"p_filters": {}},
        "search_leads": {"p_q": "commonword"},
        "home_counts": {},
        "open_lead": {"p_lead_id": lead},
        "lead_activity": {"p_lead_id": lead},
        "recent_calls": {},
        "call_card": {"p_call_id": world.calls[lead][0]},
        "mark_promise": {"p_lead_id": lead, "p_promise_key": world.open_promise[lead], "p_mark": "sent"},
        "data_freshness": {},
        "admin_list_leadership": {},
        "admin_add_leadership": {"p_email": "new.leader@example.test"},
        "admin_remove_leadership": {"p_email": "leader@example.test"},
        "admin_set_user_disabled": {"p_email": "pa.a2@example.test", "p_disabled": True},
        "admin_unmatched_owners": {},
        "admin_add_owner_alias": {"p_alias": "Unmatched Owner One", "p_person_id": world.person_ids["pa_a1"]},
        "admin_set_work_day": {"p_day": date(2026, 12, 25), "p_is_working": False},
        "me": {},
        "lead_filter_options": {},
        "home_breakdown": {},
        "personas": {},
        "persona_page": {"p_pid": "P01"},
        "admin_list_program_facts": {},
        "admin_save_program_fact": {"p_topic": "fee_plan", "p_text": "Fixture fact, edited"},
        "admin_set_program_fact_state": {"p_fact_id": FACT_DRAFT, "p_action": "approve"},
        "admin_list_playbook_snippets": {},
        "admin_save_playbook_snippet": {"p_pid": "P01", "p_trigger_kind": "objection", "p_trigger_code": "OBJ_C01",
                                        "p_text": "Fixture snippet, edited"},
        "admin_set_playbook_snippet_state": {"p_snippet_id": SNIPPET_DRAFT, "p_action": "approve"},
        "admin_access_log": {},
        "admin_list_users": {},
        "admin_list_people": {},
        "admin_list_work_days": {},
        "admin_ops_status": {},
        "admin_resume_queue": {},
        "call_list": {},
        # leadership and admin name a pod; nobody else may
        "call_list_team": {"p_pod": "Pod North"} if key in ("leader", "admin") else {},
        "lead_brief": {"p_lead_id": lead},
        # a tick only on a lead the caller owns (leadership and admin own none here: not_found)
        "call_list_mark": {"p_lead_id": min((i for i, f in world.leads.items() if f["owner"] == key),
                                            default=lead), "p_done": True},
        "admin_teams": {},
        "admin_decide_pod": {"p_pod": "Pod Matrix", "p_decision": "no_leader"},
        "admin_set_team_source": {"p_source": "hr", "p_expect_leads": 0},
        "admin_apply_teams": {},
        "export_leads_start": {"p_filters": {}},
        # no run of the caller's has this id: allowed callers get not_found (existence never revealed)
        "export_leads_page": {"p_export_id": uuid.UUID(int=0)},
        "export_lead_start": {"p_lead_id": lead},
    }[fn]


def allowed(fn: str, role: str) -> bool:
    if fn == "mark_promise":
        return role in ("pa", "manager")  # owner or the owner's manager only
    if fn in LEAD_FUNCTIONS:
        return role in ("pa", "manager", "leadership", "admin")
    if fn in ALLOWLIST_FUNCTIONS:
        return role in ("leadership", "admin")
    return role == "admin"


@pytest.mark.parametrize("fn", ALL_FUNCTIONS)
@pytest.mark.parametrize("key", ACTIVE + DENIED)
def test_role_matrix(as_user, world, fn, key):
    user = world.users[key]
    api = as_user(key)
    kwargs = args_for(world, fn, key)
    if (fn == "call_list_mark" and user.role in ("leadership", "admin")) or (
            fn == "export_leads_page" and user.role != "denied"):
        # allowed to call, but a tick needs a lead the caller owns, and they own none; a page needs
        # a run of the caller's own
        with pytest.raises(ApiError) as info:
            api.call(fn, rollback=True, **kwargs)
        assert info.value.message == "not_found", info.value
    elif user.role != "denied" and allowed(fn, user.role):
        result = api.call(fn, rollback=True, **kwargs)
        assert result is not None
    else:
        with pytest.raises(ApiError) as info:
            api.call(fn, rollback=True, **kwargs)
        assert info.value.message == "not_authorised", info.value
        assert info.value.sqlstate == "42501"


# 20261218002500_formatted_date_filter: the date filter keys change nothing about who may call
DATE_FILTERS = [{"entry_month": "m1"}, {"entry_month": "none"},
                {"entry_from": "2026-10-01", "entry_to": "2026-10-31"}, {"entry_to": "2026-10-02"}]


@pytest.mark.parametrize("filters", DATE_FILTERS)
@pytest.mark.parametrize("key", ACTIVE + DENIED)
def test_role_matrix_with_a_date_filter(as_user, world, key, filters):
    user = world.users[key]
    api = as_user(key)
    if user.role == "denied":
        with pytest.raises(ApiError) as info:
            api.call("list_leads", rollback=True, p_filters=filters)
        assert info.value.message == "not_authorised" and info.value.sqlstate == "42501"
    else:
        page = api.call("list_leads", rollback=True, p_filters=filters)
        assert {r["lead_id"] for r in page["rows"]} <= world.scope[key]


@pytest.mark.parametrize("fn", ALL_FUNCTIONS)
def test_anon_cannot_call_anything(as_user, world, fn):
    api = as_user(None)
    with pytest.raises(ApiError) as info:
        api.call(fn, rollback=True, **args_for(world, fn, "pa_a1"))
    assert info.value.sqlstate == "42501"
    assert "permission denied" in info.value.message


@pytest.mark.parametrize("fn", ALL_FUNCTIONS)
def test_signed_in_token_for_unknown_user_is_refused(conn, world, fn):
    from helpers import Api, User, uid

    ghost = User(key="ghost", email="ghost@example.test", user_id=uid("ghost"), role="denied")
    with pytest.raises(ApiError) as info:
        Api(conn, ghost).call(fn, rollback=True, **args_for(world, fn, "pa_a1"))
    assert info.value.message == "not_authorised"


def test_missing_subject_claim_is_refused(as_user):
    api = as_user("pa_a1", sub="")
    with pytest.raises(ApiError) as info:
        api.call("home_counts")
    assert info.value.message == "not_authorised"
    api = as_user("pa_a1", sub="not-a-uuid")
    with pytest.raises(ApiError) as info:
        api.call("home_counts")
    assert info.value.message == "not_authorised"
