"""Show or set the hosted project's API and sign-in settings through the Supabase Management API.

usage:
  python tools/deploy/auth_config.py --env-file <path> show
  python tools/deploy/auth_config.py --env-file <path> set

Env file keys:
  SUPABASE_PROJECT_REF, SUPABASE_ACCESS_TOKEN   the project and a personal access token
  SITE_URL                                      the app's address, e.g. https://hub.example.com
  REDIRECT_URLS                                 optional, comma-separated extra allowed redirect URLs
  GOOGLE_OAUTH_CLIENT_ID, GOOGLE_OAUTH_CLIENT_SECRET
                                                optional; when both are set, Google sign-in is turned on

`set` applies what supabase/config.toml describes: the API exposes schemas `api` and `app`
only (extra search path `extensions`, at most 1000 rows); email, phone and anonymous sign-in
are off; the two sign-in hooks point at the Postgres functions; an email change must be
confirmed from both addresses; tokens last an hour; the site URL and redirect allow list are
set. `show` prints those settings; secret values are shown only as set or not set.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import deploylib
from deploylib import ManagementApi, ToolError

EXPOSED_SCHEMAS = "api,app"
HOOK_BEFORE_USER_CREATED = "pg-functions://postgres/private/hook_before_user_created"
HOOK_CUSTOM_ACCESS_TOKEN = "pg-functions://postgres/private/hook_custom_access_token"  # noqa: S105 - a hook URI
SHOWN_AUTH_KEYS = (
    "site_url", "uri_allow_list", "disable_signup", "external_email_enabled", "external_phone_enabled",
    "external_anonymous_users_enabled", "external_google_enabled", "external_google_skip_nonce_check",
    "mailer_secure_email_change_enabled", "jwt_exp",
    "hook_custom_access_token_enabled", "hook_custom_access_token_uri",
    "hook_before_user_created_enabled", "hook_before_user_created_uri",
)  # fmt: skip
SECRET_AUTH_KEYS = ("external_google_client_id", "external_google_secret")


def https_url(raw: str, name: str) -> str:
    """An https URL (http only for localhost), without a trailing slash."""
    value = raw.strip().rstrip("/")
    parts = urlsplit(value)
    local = parts.hostname in ("localhost", "127.0.0.1")
    if parts.scheme not in ("https", "http") or not parts.hostname or (parts.scheme == "http" and not local):
        raise ToolError(f"{name} must be an https:// address")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ToolError(f"{name} must be a plain address (no user, query or fragment)")
    return value


def postgrest_body() -> dict[str, Any]:
    return {"db_schema": EXPOSED_SCHEMAS, "db_extra_search_path": "extensions", "max_rows": 1000}


def auth_body(env: Mapping[str, str]) -> dict[str, Any]:
    """The auth settings `set` sends. Google keys only when both are present."""
    deploylib.require(env, "SITE_URL")
    site = https_url(env["SITE_URL"], "SITE_URL")
    redirects = [site, *(https_url(u, "REDIRECT_URLS") for u in env.get("REDIRECT_URLS", "").split(",") if u.strip())]
    allow = ",".join(dict.fromkeys(f"{u}/**" for u in redirects))
    body: dict[str, Any] = {
        "site_url": site,
        "uri_allow_list": allow,
        "disable_signup": False,  # accounts come from Google sign-in; the hook refuses other domains
        "external_email_enabled": False,
        "external_phone_enabled": False,
        "external_anonymous_users_enabled": False,
        "mailer_secure_email_change_enabled": True,
        "jwt_exp": 3600,
        "hook_before_user_created_enabled": True,
        "hook_before_user_created_uri": HOOK_BEFORE_USER_CREATED,
        "hook_custom_access_token_enabled": True,
        "hook_custom_access_token_uri": HOOK_CUSTOM_ACCESS_TOKEN,
    }
    cid, sec = env.get("GOOGLE_OAUTH_CLIENT_ID", ""), env.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
    if cid and sec:
        body.update({
            "external_google_enabled": True,
            "external_google_client_id": cid,
            "external_google_secret": sec,
            "external_google_skip_nonce_check": False,
        })
    return body


def summarise_auth(a: Mapping[str, Any]) -> dict[str, Any]:
    out = {k: a.get(k) for k in SHOWN_AUTH_KEYS}
    for k in SECRET_AUTH_KEYS:
        out[k] = "set" if a.get(k) else "not set"
    return out


def show(api: ManagementApi, out=print) -> int:
    s, p = api.call("GET", "/postgrest")
    if s != 200:
        out(f"postgrest: HTTP {s} {p}")
        return 1
    out("postgrest: " + str({k: p.get(k) for k in ("db_schema", "db_extra_search_path", "max_rows")}))
    s, a = api.call("GET", "/config/auth")
    if s != 200:
        out(f"auth: HTTP {s} {a}")
        return 1
    for k, v in summarise_auth(a).items():
        out(f"auth {k}: {v}")
    return 0


def set_all(api: ManagementApi, env: Mapping[str, str], out=print) -> int:
    body = auth_body(env)
    s, p = api.call("PATCH", "/postgrest", postgrest_body())
    out(f"set postgrest: HTTP {s}" + ("" if s < 300 else f" {p}"))
    if s >= 300:
        return 1
    s, a = api.call("PATCH", "/config/auth", body)
    out(f"set auth: HTTP {s}" + ("" if s < 300 else f" {a}"))
    if "external_google_enabled" not in body:
        out("Google keys not in the env file: the Google provider was left as it is")
    return 0 if s < 300 else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="auth_config.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--env-file", required=True)
    p.add_argument("command", choices=("show", "set"))
    return p


def main(argv: list[str] | None = None, *, base: str = deploylib.MANAGEMENT_API) -> int:
    args = build_parser().parse_args(argv)
    hidden: list[str] = []
    try:
        env = deploylib.load_env(args.env_file)
        hidden = deploylib.secret_values(env, [env.get("GOOGLE_OAUTH_CLIENT_ID", "")])
        deploylib.require(env, "SUPABASE_PROJECT_REF", "SUPABASE_ACCESS_TOKEN")
        api = ManagementApi(env["SUPABASE_PROJECT_REF"], env["SUPABASE_ACCESS_TOKEN"], base=base, secrets=hidden)
        if args.command == "set":
            code = set_all(api, env)
            if code:
                return code
        return show(api)
    except ToolError as e:
        return deploylib.fail(deploylib.mask(str(e), hidden))
    except Exception as e:
        return deploylib.fail("failed: " + deploylib.describe_error(e, hidden))


if __name__ == "__main__":
    sys.exit(main())
