"""Role and active state come from the tables on every call: a change takes effect on the
very next call, even though the caller's token (its claims) has not changed."""

from __future__ import annotations

from helpers import expect_error, list_all


def test_inactive_in_hr_is_refused_on_next_call(su, as_user, world):
    api = as_user("pa_a1")  # the same claims throughout: an "old token"
    assert api.call("home_counts")["in_scope"] == 5
    su.execute("update private.person set is_active = false where email = 'pa.a1@example.test'")
    try:
        expect_error("not_authorised", api.call, "home_counts")
        expect_error("not_authorised", api.call, "open_lead", p_lead_id="T-A1-001")
    finally:
        su.execute("update private.person set is_active = true where email = 'pa.a1@example.test'")
    assert api.call("home_counts")["in_scope"] == 5


def test_admin_disable_takes_effect_on_next_call(as_user, world):
    target = as_user("pa_a2")
    admin = as_user("admin")
    assert target.call("home_counts")["in_scope"] == 4
    admin.call("admin_set_user_disabled", p_email="pa.a2@example.test", p_disabled=True)
    try:
        expect_error("not_authorised", target.call, "home_counts")
        expect_error("not_authorised", target.call, "list_leads")
    finally:
        admin.call("admin_set_user_disabled", p_email="pa.a2@example.test", p_disabled=False)
    assert target.call("home_counts")["in_scope"] == 4


def test_allowlist_change_widens_and_narrows_on_next_call(su, as_user, world):
    api = as_user("pa_a1")
    assert {r["lead_id"] for r in list_all(api)} == world.scope["pa_a1"]
    su.execute("insert into private.leadership_allowlist (email, added_by) values ('pa.a1@example.test', 'test')")
    try:
        assert {r["lead_id"] for r in list_all(api)} == world.all_leads
    finally:
        su.execute("delete from private.leadership_allowlist where email = 'pa.a1@example.test'")
    assert {r["lead_id"] for r in list_all(api)} == world.scope["pa_a1"]


def test_level_change_changes_role_on_next_call(su, as_user, world):
    user = world.users["pa_a1"]
    api = as_user("pa_a1")
    api.call("home_counts")
    su.execute("update private.person set level = 'L4' where email = 'pa.a1@example.test'")
    try:
        api.call("list_leads", p_size=1)
        role = su.execute(
            "select app_role from private.access_log where user_id = %s and action = 'list' order by id desc limit 1",
            [user.user_id],
        ).fetchone()[0]
        assert role == "manager"
    finally:
        su.execute("update private.person set level = 'L2' where email = 'pa.a1@example.test'")


def test_claims_in_the_token_grant_nothing(as_user, world):
    # A token that claims admin (stale, or forged in the claims) does not make a PA an admin.
    api = as_user("pa_a1", app_role="admin", person_id=world.person_ids["mgr_a"])
    expect_error("not_authorised", api.call, "admin_unmatched_owners")
    assert {r["lead_id"] for r in list_all(api)} == world.scope["pa_a1"]


def test_removed_from_allowlist_loses_leadership_on_next_call(su, as_user, world):
    api = as_user("leader")
    assert api.call("home_counts")["in_scope"] == len(world.all_leads)
    su.execute("delete from private.leadership_allowlist where email = 'leader@example.test'")
    try:
        expect_error("not_authorised", api.call, "home_counts")
    finally:
        su.execute("insert into private.leadership_allowlist (email, added_by) values ('leader@example.test', 'x')")


def test_domain_change_locks_everyone_out(su, as_user):
    su.execute("update private.app_flag set value = '\"other.test\"' where name = 'allowed_email_domain'")
    try:
        expect_error("not_authorised", as_user("admin").call, "home_counts")
        expect_error("not_authorised", as_user("pa_a1").call, "home_counts")
    finally:
        su.execute("update private.app_flag set value = '\"example.test\"' where name = 'allowed_email_domain'")
