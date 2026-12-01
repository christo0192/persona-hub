"""Sign-in hooks (design 6), called the way Supabase Auth calls them: as supabase_auth_admin."""

from __future__ import annotations

import json

import psycopg
import pytest
from psycopg.types.json import Jsonb

from helpers import DOMAIN, uid


def run_hook(conn, name: str, event: dict, role: str = "supabase_auth_admin", commit: bool = False):
    with conn.transaction(force_rollback=not commit):
        conn.execute(f"set local role {role}")
        return conn.execute(f"select private.{name}(%s)", [Jsonb(event)]).fetchone()[0]


def new_user_event(email: str, provider: str = "google", hd: str | None = DOMAIN) -> dict:
    user_metadata = {"email": email, "email_verified": True, "full_name": "Synthetic Person"}
    if hd is not None:
        user_metadata["custom_claims"] = {"hd": hd}
    return {
        "metadata": {"name": "before-user-created", "uuid": "00000000-0000-0000-0000-000000000000"},
        "user": {
            "id": str(uid(email)),
            "aud": "authenticated",
            "role": "",
            "email": email,
            "app_metadata": {"provider": provider, "providers": [provider]},
            "user_metadata": user_metadata,
            "identities": [],
        },
    }


ALLOW = {}


@pytest.mark.parametrize(
    ("event", "allowed"),
    [
        (new_user_event(f"someone@{DOMAIN}"), True),
        (new_user_event(f"Someone@{DOMAIN.upper()}"), True),
        (new_user_event(f"someone@{DOMAIN}", hd=None), True),  # hd missing: email domain decides
        (new_user_event("someone@elsewhere.test"), False),
        (new_user_event(f"someone@sub.{DOMAIN}"), False),
        (new_user_event(f"someone@{DOMAIN}.evil.test"), False),
        (new_user_event(f"someone@{DOMAIN}", hd="elsewhere.test"), False),
        (new_user_event(f"someone@{DOMAIN}", provider="email"), False),
        (new_user_event(f"a@b@{DOMAIN}"), False),
        (new_user_event(""), False),
    ],
)
def test_before_user_created(su, world, event, allowed):
    result = run_hook(su, "hook_before_user_created", event)
    if allowed:
        assert result == ALLOW
    else:
        assert result["error"]["http_code"] == 403


def test_before_user_created_hd_in_identity_data(su, world):
    event = new_user_event(f"someone@{DOMAIN}", hd=None)
    event["user"]["identities"] = [{"identity_data": {"custom_claims": {"hd": "elsewhere.test"}}}]
    assert "error" in run_hook(su, "hook_before_user_created", event)


def test_before_user_created_requires_hd_when_configured(su, world):
    with su.transaction(force_rollback=True):
        su.execute("update private.app_flag set value = 'true' where name = 'require_hd_claim'")
        su.execute("set local role supabase_auth_admin")
        no_hd = su.execute("select private.hook_before_user_created(%s)",
                           [Jsonb(new_user_event(f"x@{DOMAIN}", hd=None))]).fetchone()[0]
        with_hd = su.execute("select private.hook_before_user_created(%s)",
                             [Jsonb(new_user_event(f"x@{DOMAIN}"))]).fetchone()[0]
    assert "error" in no_hd
    assert with_hd == ALLOW


def test_before_user_created_refuses_everyone_until_domain_is_set(su, world):
    with su.transaction(force_rollback=True):
        su.execute("update private.app_flag set value = 'null' where name = 'allowed_email_domain'")
        su.execute("set local role supabase_auth_admin")
        result = su.execute("select private.hook_before_user_created(%s)",
                            [Jsonb(new_user_event(f"x@{DOMAIN}"))]).fetchone()[0]
    assert "error" in result


def token_event(user_id, email: str, method: str = "oauth") -> dict:
    return {
        "user_id": str(user_id),
        "authentication_method": method,
        "claims": {
            "aud": "authenticated", "exp": 1900000000, "iat": 1800000000, "sub": str(user_id),
            "email": email, "phone": "", "role": "authenticated", "aal": "aal1",
            "session_id": "00000000-0000-0000-0000-000000000001", "is_anonymous": False,
        },
    }


@pytest.mark.parametrize(
    ("email", "role"),
    [
        ("pa.a1@example.test", "pa"),
        ("mgr.a@example.test", "manager"),
        ("mgr.b@example.test", "manager"),  # role in HR is Manager although the level is L3
        ("leader@example.test", "leadership"),
        ("admin@example.test", "admin"),
        ("pa.left@example.test", "none"),  # inactive in HR
        ("stranger@example.test", "none"),  # not in HR, not allowlisted
        ("pa.a1@elsewhere.test", "none"),  # wrong domain
    ],
)
def test_token_hook_claims(su, world, email, role):
    user_id = uid("token-" + email)
    result = run_hook(su, "hook_custom_access_token", token_event(user_id, email))
    claims = result["claims"]
    assert claims["app_role"] == role
    # the standard claims pass through untouched; the Postgres role stays "authenticated"
    assert claims["role"] == "authenticated"
    assert claims["sub"] == str(user_id) and claims["aud"] == "authenticated"
    if role in ("pa", "manager"):
        assert claims["person_id"] is not None


def test_token_hook_records_user_and_logs_signin(su, world):
    user_id = uid("hook-new-user")
    email = "stranger.two@example.test"
    try:
        run_hook(su, "hook_custom_access_token", token_event(user_id, email), commit=True)
        row = su.execute("select email, app_role, resolved_from from private.app_user where user_id = %s",
                         [user_id]).fetchone()
        assert row == (email, "none", "not_found")
        log = su.execute("select action, app_role, filters from private.access_log where user_id = %s",
                         [user_id]).fetchall()
        assert len(log) == 1 and log[0][0] == "signin" and log[0][1] == "none"
        # a token refresh for a user with a role is not logged again
        su.execute("insert into private.leadership_allowlist (email, added_by) values (%s, 'test')", [email])
        run_hook(su, "hook_custom_access_token", token_event(user_id, email, "token_refresh"), commit=True)
        assert su.execute("select count(*) from private.access_log where user_id = %s", [user_id]).fetchone()[0] == 1
        assert su.execute("select app_role from private.app_user where user_id = %s", [user_id]).fetchone()[0] == \
            "leadership"
    finally:
        su.execute("delete from private.leadership_allowlist where email = %s", [email])
        su.execute("delete from private.app_user where user_id = %s", [user_id])


def test_disabled_flag_survives_a_recreated_account(su, world):
    email = "pa.disabled@example.test"
    new_id = uid("recreated-account")
    with su.transaction(force_rollback=True):
        su.execute("set local role supabase_auth_admin")
        claims = su.execute("select private.hook_custom_access_token(%s)",
                            [Jsonb(token_event(new_id, email))]).fetchone()[0]["claims"]
        su.execute("reset role")
        row = su.execute("select user_id, disabled_by_admin from private.app_user where email = %s",
                         [email]).fetchone()
    assert claims["app_role"] == "none"
    assert row == (new_id, True)


def test_changed_auth_email_cannot_pick_up_another_role(su, world):
    """pa_a1's auth email changes to the leadership address: the user id stays bound to
    the first email, keeps the PA role, and the change is logged."""
    user = world.users["pa_a1"]
    with su.transaction(force_rollback=True):
        su.execute("set local role supabase_auth_admin")
        claims = su.execute("select private.hook_custom_access_token(%s)",
                            [Jsonb(token_event(user.user_id, "leader@example.test", "token_refresh"))]
                            ).fetchone()[0]["claims"]
        su.execute("reset role")
        stored = su.execute("select email, app_role from private.app_user where user_id = %s",
                            [user.user_id]).fetchone()
        logged = su.execute(
            "select filters ->> 'email_changed' from private.access_log where user_id = %s and action = 'signin' "
            "order by id desc limit 1", [user.user_id]).fetchone()[0]
    assert claims["app_role"] == "pa"
    assert stored == ("pa.a1@example.test", "pa")
    assert logged == "true"


@pytest.mark.parametrize(
    ("providers", "provider", "allowed"),
    [
        ('["google"]', "google", True),
        ('["google"]', "email", False),
        ('["google"]', None, False),
        ("[]", "google", False),
        ("null", None, True),  # explicit null switches the provider check off
        ("null", "email", True),
        ('"google"', "google", False),  # not an array: refused
    ],
)
def test_provider_setting(su, world, providers, provider, allowed):
    event = new_user_event(f"someone@{DOMAIN}")
    if provider is None:
        del event["user"]["app_metadata"]["provider"]
    else:
        event["user"]["app_metadata"]["provider"] = provider
    with su.transaction(force_rollback=True):
        su.execute("update private.app_flag set value = %s::jsonb where name = 'signin_providers'", [providers])
        su.execute("set local role supabase_auth_admin")
        result = su.execute("select private.hook_before_user_created(%s)", [Jsonb(event)]).fetchone()[0]
    assert (result == ALLOW) is allowed, result


def test_missing_provider_setting_refuses(su, world):
    with su.transaction(force_rollback=True):
        su.execute("delete from private.app_flag where name = 'signin_providers'")
        su.execute("set local role supabase_auth_admin")
        result = su.execute("select private.hook_before_user_created(%s)",
                            [Jsonb(new_user_event(f"someone@{DOMAIN}"))]).fetchone()[0]
    assert "error" in result


def test_token_hook_never_fails(su, world):
    for event in ({}, {"user_id": "not-a-uuid", "claims": {}}, {"user_id": str(uid("x")), "claims": "oops"}):
        result = run_hook(su, "hook_custom_access_token", event)
        assert result["claims"]["app_role"] == "none"


@pytest.mark.parametrize("role", ["authenticated", "anon", "service_role"])
@pytest.mark.parametrize("hook", ["hook_before_user_created", "hook_custom_access_token"])
def test_hooks_not_callable_by_api_roles(su, world, role, hook):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        run_hook(su, hook, {"claims": {}}, role=role)


def test_jwt_uid_matches_supabase_auth_uid(su, world):
    claims = {"sub": str(uid("pa_a1")), "role": "authenticated"}
    with su.transaction(force_rollback=True):
        su.execute("select set_config('request.jwt.claims', %s, true)", [json.dumps(claims)])
        mine, theirs = su.execute("select private.jwt_uid(), auth.uid()").fetchone()
    assert mine == theirs == uid("pa_a1")
