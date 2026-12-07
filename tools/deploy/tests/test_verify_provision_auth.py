"""verify.py, provision.py and auth_config.py (the Management API against a local stub)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import auth_config
import deploylib
import provision
import verify
from conftest import as_url, write_env
from deploylib import ToolError

REF = "abcdefghij0123456789"


def _conn(conninfo: str):
    return deploylib.connect(deploylib.parse_db_url(as_url(conninfo)), [], autocommit=True)


# --- verify ---------------------------------------------------------------------------------


def test_closed_door_checks_pass_on_the_migrated_schema(migrated_db):
    conn = _conn(migrated_db)
    try:
        checks = verify.database_checks(conn)
    finally:
        conn.close()
    assert [c for c in checks if not c.ok] == []
    assert len(checks) == 6


def test_closed_door_checks_name_what_is_open(migrated_db):
    conn = _conn(migrated_db)
    try:
        conn.execute("create table public.deploy_tools_open (x int)")
        conn.execute("create function public.deploy_tools_fn() returns int language sql as 'select 1'")
        conn.execute("grant execute on function public.deploy_tools_fn() to anon")
        failed = {c.name: c.detail for c in verify.database_checks(conn) if not c.ok}
        assert "public.deploy_tools_open" in failed["row-level security on every table"]
        assert "public.deploy_tools_fn()" in failed["no function executable by anon"]
        allowed = verify.database_checks(conn, allow_anon=["public.deploy_tools_fn"])
        assert all(c.ok for c in allowed if c.name == "no function executable by anon")
    finally:
        conn.close()


def _anon_check(conn, **kw) -> verify.Check:
    return next(c for c in verify.database_checks(conn, **kw) if c.name == "no function executable by anon")


def test_trigger_functions_executable_by_anon_are_not_counted(migrated_db):
    # As on a hosted project: an event-trigger function in `public`, fired by an event trigger
    # (creating the event trigger needs the superuser the test connection is), with EXECUTE for anon.
    conn = _conn(migrated_db)
    try:
        conn.execute("create function public.deploy_tools_evt() returns event_trigger language plpgsql "
                     "as 'begin end'")
        conn.execute("create event trigger deploy_tools_evt on ddl_command_end "
                     "execute function public.deploy_tools_evt()")
        conn.execute("create function app.deploy_tools_trg() returns trigger language plpgsql "
                     "as 'begin return new; end'")
        conn.execute("grant execute on function public.deploy_tools_evt(), app.deploy_tools_trg() to anon")
        assert conn.execute("select has_function_privilege('anon', 'public.deploy_tools_evt()', 'execute') "
                            "and has_function_privilege('anon', 'app.deploy_tools_trg()', 'execute')").fetchone()[0]
        check = _anon_check(conn)
        assert check.ok and check.detail == ""
    finally:
        conn.execute("drop event trigger if exists deploy_tools_evt")
        conn.close()


def test_ordinary_function_next_to_trigger_functions_still_fails(migrated_db):
    conn = _conn(migrated_db)
    try:
        conn.execute("create function public.deploy_tools_evt() returns event_trigger language plpgsql "
                     "as 'begin end'")
        conn.execute("create function public.deploy_tools_trg() returns trigger language plpgsql "
                     "as 'begin return new; end'")
        conn.execute("create function public.deploy_tools_int() returns integer language sql as 'select 1'")
        conn.execute("grant execute on function public.deploy_tools_evt(), public.deploy_tools_trg(), "
                     "public.deploy_tools_int() to anon")
        check = _anon_check(conn)
        assert not check.ok
        assert "public.deploy_tools_int()" in check.detail
        assert "deploy_tools_evt" not in check.detail and "deploy_tools_trg" not in check.detail
        assert "trigger functions are not counted" in check.detail
        assert _anon_check(conn, allow_anon=["public.deploy_tools_int"]).ok
    finally:
        conn.close()


REFUSED = verify.HttpResult(406, "PGRST106")


def _answers():
    return {("POST", "api"): verify.HttpResult(401, "42501"), ("POST", "net"): REFUSED,
            **{("GET", s): REFUSED for s in ("private", "public", "net", "cron", "vault", "extensions")}}


def _fake(answers, seen=None):
    def fake(base, key, method, path, headers, body=None):
        if seen is not None:
            seen.append((method, path, dict(headers)))
        answer = answers[(method, headers.get("Content-Profile") or headers.get("Accept-Profile"))]
        if isinstance(answer, Exception):
            raise answer
        return answer
    return fake


def test_http_checks_judge_status_and_codes():
    answers, seen = _answers(), []
    checks = verify.http_checks("https://x", "anon", call=_fake(answers, seen))
    assert all(c.ok for c in checks)
    assert [c.name for c in checks] == [
        "unsigned call to api.data_freshness is refused",
        *(f"schema {s} is not exposed by the API" for s in ("private", "public", "net", "cron", "vault", "extensions")),
        "anon rpc call into schema net (net.check_worker_is_up) is refused by the API"]
    assert verify.api_refuses_net(checks)
    # the rpc into net names a function that sends nothing, never one of pg_net's request functions
    rpc = [(m, p, h) for m, p, h in seen if h.get("Content-Profile") == "net"]
    assert rpc == [("POST", "/rest/v1/rpc/check_worker_is_up", {"Content-Profile": "net"})]
    assert not any(word in p for _m, p, _h in seen for word in ("http_post", "http_get", "http_delete"))

    answers[("POST", "api")] = verify.HttpResult(200, "")
    answers[("GET", "private")] = verify.HttpResult(200, "")
    failed = [c.name for c in verify.http_checks("https://x", "anon", call=_fake(answers)) if not c.ok]
    assert failed == ["unsigned call to api.data_freshness is refused", "schema private is not exposed by the API"]


@pytest.mark.parametrize(("key", "answer"), [
    (("GET", "net"), verify.HttpResult(200, "")),
    (("GET", "net"), verify.HttpResult(404, "PGRST205")),  # exposed, the table just is not there
    (("POST", "net"), verify.HttpResult(404, "PGRST202")),  # exposed, the function just is not there
    (("POST", "net"), verify.HttpResult(200, "")),
    (("GET", "net"), OSError("no route")),
])
def test_an_exposed_or_unanswered_net_fails_its_line_and_the_platform_defaults(key, answer):
    answers = _answers()
    answers[key] = answer
    checks = verify.http_checks("https://x", "anon", call=_fake(answers))
    failed = [c for c in checks if not c.ok]
    assert len(failed) == 1 and ("net" in failed[0].name)
    if isinstance(answer, Exception):
        assert failed[0].detail == "no answer (OSError)"
    assert not verify.api_refuses_net(checks)
    assert not verify.api_refuses_net([])  # the HTTP checks did not run at all


def test_a_refused_cron_vault_or_extensions_schema_does_not_count_for_net():
    answers = _answers()
    answers[("GET", "vault")] = verify.HttpResult(200, "")
    checks = verify.http_checks("https://x", "anon", call=_fake(answers))
    assert [c.name for c in checks if not c.ok] == ["schema vault is not exposed by the API"]
    assert verify.api_refuses_net(checks)  # that line fails the run on its own


# --- the extension check, from invented rows of EXTENSION_REACH_SQL ---------------------------


def _row(role, kind, name, *, usage=True, owner_ours=False, grants=1, foreign=1):
    """An invented row: by default a pg_net-style platform default (foreign owner and grantor)."""
    schema = name if kind == "schema" else name.split(".", 1)[0]
    return (role, kind, name, schema, usage, owner_ours, grants, foreign)


def _reach(*rows):
    def q(sql, params):
        assert sql == verify.EXTENSION_REACH_SQL
        assert params["roles"] == ["anon", "authenticated"] and params["schemas"] == ["cron", "net", "vault"]
        assert params["function_privileges"] == ["EXECUTE"]
        return list(rows)
    return verify.extension_reach(q)


NET_DEFAULT_ROWS = [_row("anon", "schema", "net"), _row("authenticated", "schema", "net"),
                    _row("anon", "function", "net.check_worker_is_up()"),
                    _row("authenticated", "function", "net.check_worker_is_up()"),
                    _row("anon", "table", "net.http_request_queue", grants=7, foreign=7),
                    _row("anon", "sequence", "net.http_request_queue_id_seq", grants=3, foreign=3)]


def test_a_cron_item_without_schema_usage_is_ignored():
    reach = _reach(_row("anon", "function", "cron.schedule(text, text, text)", usage=False, owner_ours=True,
                        foreign=0),
                   _row("authenticated", "table", "cron.job", usage=False, grants=2, foreign=2))
    assert reach == []
    check = verify.extension_check(reach)
    assert check.ok and check.note == "" and check.detail == ""


def test_net_items_of_a_foreign_owner_and_grantor_are_platform_defaults_when_the_api_refuses_net():
    reach = _reach(*NET_DEFAULT_ROWS)
    assert all(r.platform_default for r in reach)
    check = verify.extension_check(reach, api_refuses_net=True)
    assert check.ok
    assert check.note == "4 pg_net platform defaults, not revocable; the API refuses the schema"  # objects
    lines: list[str] = []
    verify.report([check], lines.append)
    assert lines[0] == ("PASS  anon and authenticated cannot reach pg_cron, pg_net or the vault  "
                        "(4 pg_net platform defaults, not revocable; the API refuses the schema)")


@pytest.mark.parametrize(("api", "why"), [
    (None, "the API check did not run (--skip-http)"),
    (False, "the API check did not find schema net refused"),
])
def test_platform_defaults_fail_without_a_passing_api_check(api, why):
    check = verify.extension_check(_reach(*NET_DEFAULT_ROWS), api_refuses_net=api)
    assert not check.ok
    assert check.detail.startswith(f"4 pg_net platform defaults not accepted, {why}: ")
    assert "anon: function net.check_worker_is_up()" in check.detail and "authenticated: schema net" in check.detail
    lines: list[str] = []
    assert verify.report([check], lines.append) == 1
    assert lines[0].startswith("FAIL  anon and authenticated cannot reach pg_cron, pg_net or the vault  [4 pg_net")


@pytest.mark.parametrize(("row", "label"), [
    # granted by the connected role (or another of ours): revocable, so it must be closed
    (_row("anon", "function", "net.http_get(url text)", foreign=0), "anon: function net.http_get(url text)"),
    # one of two grants is ours
    (_row("anon", "table", "net._http_response", grants=2, foreign=1), "anon: table net._http_response"),
    # owned by us, even when the grant is foreign
    (_row("authenticated", "function", "net.f()", owner_ours=True), "authenticated: function net.f()"),
    # reachable through no grant at all (ownership or membership)
    (_row("anon", "sequence", "net.s", grants=0, foreign=0), "anon: sequence net.s"),
    # the vault and the scheduler never have platform defaults, whoever granted them
    (_row("anon", "table", "vault.decrypted_secrets"), "anon: table vault.decrypted_secrets"),
    (_row("authenticated", "schema", "cron"), "authenticated: schema cron"),
])
def test_anything_else_reachable_fails_even_when_the_api_refuses_net(row, label):
    reach = _reach(*NET_DEFAULT_ROWS, row)
    check = verify.extension_check(reach, api_refuses_net=True)
    assert not check.ok
    assert check.detail == f"{label} (4 pg_net platform defaults accepted besides: the API refuses the schema)"
    alone = verify.extension_check(_reach(row), api_refuses_net=True)
    assert not alone.ok and alone.detail == label


def test_allow_anon_function_exempts_a_function_and_nothing_else():
    reach = _reach(_row("anon", "function", "vault.f(x text)"), _row("anon", "table", "vault.t"))
    check = verify.extension_check(reach, ["vault.f"], api_refuses_net=True)
    assert not check.ok and check.detail == "anon: table vault.t"
    assert verify.extension_check(reach[:1], ["vault.f"]).ok


class _FakeConn:
    def close(self):
        return None

    def execute(self, *_a):
        return None


@pytest.mark.parametrize(("args", "net_answer", "expected"), [
    ([], REFUSED, True),
    ([], verify.HttpResult(200, ""), False),
    (["--skip-http"], REFUSED, None),
])
def test_verify_cli_passes_what_the_api_check_found_to_the_extension_check(tmp_path, capsys, monkeypatch, args,
                                                                         net_answer, expected):
    answers = _answers()
    answers[("GET", "net")] = net_answer
    real_http_checks = verify.http_checks
    monkeypatch.setattr(verify, "http_checks", lambda base, key: real_http_checks(base, key, call=_fake(answers)))
    got: list = []

    def database_checks(conn, allow, api):
        got.append(api)
        return [verify.extension_check(_reach(*NET_DEFAULT_ROWS), allow, api)]

    monkeypatch.setattr(verify, "database_checks", database_checks)
    monkeypatch.setattr(deploylib, "connect_from_env", lambda *_a, **_k: _FakeConn())
    env = write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": f"postgresql://postgres.{REF}:pw@db.example.test/x",
                                          "SUPABASE_PROJECT_REF": REF, "SUPABASE_URL": f"https://{REF}.supabase.co",
                                          "SUPABASE_ANON_KEY": "anon-key"})
    code = verify.main(["--env-file", str(env), *args])
    assert got == [expected]
    out = capsys.readouterr().out
    first = out.splitlines()[0]
    assert first.startswith("PASS" if expected else "FAIL")
    assert first.startswith(("PASS  anon and authenticated", "FAIL  anon and authenticated"))  # database lines first
    assert code == (0 if expected else 1)


class _Stub(BaseHTTPRequestHandler):
    """Answers every request from `routes[(method, path)]` and records what it got."""

    routes: dict = {}
    seen: list = []

    def _go(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        type(self).seen.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        status, payload = type(self).routes.get((self.command, self.path), (404, {"message": "no route"}))
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PATCH = _go

    def log_message(self, *args):
        return


@pytest.fixture
def stub():
    _Stub.routes, _Stub.seen = {}, []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", _Stub
    srv.shutdown()
    srv.server_close()


def test_http_call_reads_status_and_postgrest_code(stub):
    base, s = stub
    s.routes[("GET", "/rest/v1/lead?select=lead_id&limit=1")] = (406, {"code": "PGRST106", "message": "no"})
    r = verify.http_call(base, "anon-key", "GET", "/rest/v1/lead?select=lead_id&limit=1", {"Accept-Profile": "private"})
    assert r == verify.HttpResult(406, "PGRST106")
    assert s.seen[0][2]["apikey"] == "anon-key"


def test_verify_cli_database_only_on_a_local_database(migrated_db, tmp_path, capsys):
    env = write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": as_url(migrated_db)})
    assert verify.main(["--env-file", str(env), "--local", "--skip-http"]) == 0
    out = capsys.readouterr().out
    assert out.count("PASS") == 6 and "0 failed" in out


def test_verify_cli_refuses_a_supabase_url_of_another_project(tmp_path, capsys):
    env = write_env(tmp_path / ".env.t", {"SUPABASE_URL": "https://zyxwvutsrq9876543210.supabase.co",
                                          "SUPABASE_ANON_KEY": "k", "SUPABASE_PROJECT_REF": REF})
    assert verify.main(["--env-file", str(env), "--skip-db"]) == 1
    assert "REFUSED" in capsys.readouterr().err


# --- provision ------------------------------------------------------------------------------


def test_domain_and_admin_rules():
    assert provision.parse_domain(" Example.COM ") == "example.com"
    for bad in ("example", "exa mple.com", "@example.com", "-x.com", "x.c"):
        with pytest.raises(ToolError):
            provision.parse_domain(bad)
    assert provision.parse_admins("example.com", "B@example.com, a@example.com,a@example.com") == [
        "a@example.com", "b@example.com"]
    for bad in ("", "a@other.com", "a@sub.example.com", "a b@example.com", "a@example.com,x"):
        with pytest.raises(ToolError):
            provision.parse_admins("example.com", bad)
    assert provision.parse_bool("", "X") is None and provision.parse_bool("TRUE", "X") is True
    with pytest.raises(ToolError):
        provision.parse_bool("maybe", "X")


def test_worker_urls_use_the_pooler_in_both_modes():
    urls = provision.worker_urls(REF, "pw_-123", "aws-0-xx.pooler.supabase.com")
    assert urls["HUB_DATABASE_URL"] == (
        f"postgresql://hub_worker.{REF}:pw_-123@aws-0-xx.pooler.supabase.com:6543/postgres?sslmode=require")
    assert ":5432/" in urls["HUB_DATABASE_SESSION_URL"]
    with pytest.raises(ToolError):
        provision.worker_urls(REF, "pw", "evil.example.com")
    with pytest.raises(ToolError):
        provision.worker_urls(REF, "p@ss", "aws-0-xx.pooler.supabase.com")
    assert len(provision.new_password()) >= 40


@pytest.fixture
def keep_worker_password(server):
    """Restores hub_worker's password verifier after a test that changes it (the role is
    cluster-wide on the shared test server)."""
    import psycopg

    with psycopg.connect(server, autocommit=True) as c:
        before = c.execute("select rolpassword from pg_authid where rolname = 'hub_worker'").fetchone()
    yield
    with psycopg.connect(server, autocommit=True) as c:
        if before is not None:
            from psycopg import sql

            value = sql.Literal(before[0]) if before[0] else sql.SQL("null")
            c.execute(sql.SQL("alter role hub_worker password {}").format(value))


def test_provision_cli_sets_rows_and_never_prints_the_password(migrated_db, tmp_path, capsys, keep_worker_password):
    env_path = write_env(tmp_path / ".env.t", {
        "SUPABASE_DB_URL": as_url(migrated_db),
        "SUPABASE_PROJECT_REF": REF,
        "ALLOWED_DOMAIN": "example.test",
        "ADMIN_EMAILS": "boss@example.test, ops@example.test",
        "REQUIRE_HD_CLAIM": "true",
        "HUB_WORKER_DB_PASSWORD": "",
        "SUPABASE_POOLER_HOST": "aws-0-xx.pooler.supabase.com",
    })
    worker_env = tmp_path / ".env.worker"
    assert provision.main(["--env-file", str(env_path), "--local", "--worker-env", str(worker_env)]) == 0
    printed = capsys.readouterr()
    password = deploylib.load_env(env_path)["HUB_WORKER_DB_PASSWORD"]
    assert len(password) >= 40
    assert password not in printed.out + printed.err
    worker = deploylib.load_env(worker_env)
    assert password in worker["HUB_DATABASE_URL"] and password in worker["HUB_DATABASE_SESSION_URL"]
    assert len(worker["HUB_LOG_SALT"]) >= 32
    assert worker["HUB_LOG_SALT"] not in printed.out

    conn = _conn(migrated_db)
    try:
        flags = dict(conn.execute("select name, value from private.app_flag "
                                  "where name in ('allowed_email_domain', 'require_hd_claim')").fetchall())
        assert flags == {"allowed_email_domain": "example.test", "require_hd_claim": True}
        admins = [r[0] for r in conn.execute("select email from private.admin_email order by 1").fetchall()]
        assert admins == ["boss@example.test", "ops@example.test"]
        verifier = conn.execute("select rolpassword from pg_authid where rolname = 'hub_worker'").fetchone()[0]
        assert verifier.startswith("SCRAM-SHA-256$") and password not in verifier
    finally:
        conn.close()

    salt = worker["HUB_LOG_SALT"]
    assert provision.main(["--env-file", str(env_path), "--local", "--worker-env", str(worker_env)]) == 0
    assert deploylib.load_env(env_path)["HUB_WORKER_DB_PASSWORD"] == password  # kept, not rotated
    assert deploylib.load_env(worker_env)["HUB_LOG_SALT"] == salt
    assert provision.main(["--env-file", str(env_path), "--local", "--rotate-worker-password"]) == 0
    assert deploylib.load_env(env_path)["HUB_WORKER_DB_PASSWORD"] != password


def test_provision_refuses_an_unmigrated_database(scratch_db, tmp_path, capsys):
    env_path = write_env(tmp_path / ".env.t", {"SUPABASE_DB_URL": as_url(scratch_db), "ALLOWED_DOMAIN": "example.test",
                                               "ADMIN_EMAILS": "a@example.test"})
    assert provision.main(["--env-file", str(env_path), "--local"]) == 1
    assert "not migrated" in capsys.readouterr().err


# --- auth_config ----------------------------------------------------------------------------


def _auth_env(tmp_path, **extra):
    values = {"SUPABASE_PROJECT_REF": REF, "SUPABASE_ACCESS_TOKEN": "sbp_secret_token_value",
              "SITE_URL": "https://hub.example.test/", "REDIRECT_URLS": "https://preview.example.test"}
    values.update(extra)
    return write_env(tmp_path / ".env.t", values)


def test_auth_body_matches_the_repository_settings():
    body = auth_config.auth_body({"SITE_URL": "https://hub.example.test", "REDIRECT_URLS": ""})
    assert body["uri_allow_list"] == "https://hub.example.test/**"
    assert body["hook_before_user_created_uri"] == "pg-functions://postgres/private/hook_before_user_created"
    assert body["hook_custom_access_token_uri"] == "pg-functions://postgres/private/hook_custom_access_token"
    assert body["external_email_enabled"] is False and body["external_anonymous_users_enabled"] is False
    assert "external_google_enabled" not in body
    assert auth_config.postgrest_body()["db_schema"] == "api,app"
    for bad in ("http://hub.example.test", "ftp://x", "https://u:p@x.test", "https://x.test/?a=1", "hub.example.test"):
        with pytest.raises(ToolError):
            auth_config.https_url(bad, "SITE_URL")
    assert auth_config.https_url("http://localhost:5173/", "SITE_URL") == "http://localhost:5173"


def test_auth_set_sends_settings_and_shows_no_secret(stub, tmp_path, capsys):
    base, s = stub
    p = f"/projects/{REF}"
    s.routes.update({
        ("PATCH", p + "/postgrest"): (200, {}),
        ("PATCH", p + "/config/auth"): (200, {}),
        ("GET", p + "/postgrest"): (200, auth_config.postgrest_body()),
        ("GET", p + "/config/auth"): (200, {"site_url": "https://hub.example.test", "external_google_enabled": True,
                                            "external_google_client_id": "cid.apps.example",
                                            "external_google_secret": "google-secret-value"}),
    })
    env = _auth_env(tmp_path, GOOGLE_OAUTH_CLIENT_ID="cid.apps.example",
                    GOOGLE_OAUTH_CLIENT_SECRET="google-secret-value")
    assert auth_config.main(["--env-file", str(env), "set"], base=base) == 0
    printed = capsys.readouterr()
    text = printed.out + printed.err
    for secret in ("sbp_secret_token_value", "google-secret-value", "cid.apps.example"):
        assert secret not in text
    assert "auth external_google_secret: set" in text
    patches = {path: json.loads(body) for method, path, _h, body in s.seen if method == "PATCH"}
    assert patches[p + "/postgrest"]["db_schema"] == "api,app"
    sent = patches[p + "/config/auth"]
    assert sent["site_url"] == "https://hub.example.test"
    assert sent["uri_allow_list"] == "https://hub.example.test/**,https://preview.example.test/**"
    assert sent["external_google_enabled"] is True
    assert all(h["authorization"] == "Bearer sbp_secret_token_value" for _m, _p, h, _b in s.seen)


def test_auth_errors_are_masked(stub, tmp_path, capsys):
    base, s = stub
    s.routes[("GET", f"/projects/{REF}/postgrest")] = (401, {"message": "bad token sbp_secret_token_value"})
    assert auth_config.main(["--env-file", str(_auth_env(tmp_path)), "show"], base=base) == 1
    printed = capsys.readouterr()
    assert "sbp_secret_token_value" not in printed.out + printed.err
    assert "HTTP 401" in printed.out
