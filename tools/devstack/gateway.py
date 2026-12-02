"""Local stand-in for the Supabase API gateway, plus the dev-only sign-in endpoint.

Started by devstack.py; never deployed. Listens on 127.0.0.1 only.

  /rest/v1/*            forwarded to PostgREST, as the Supabase gateway does: an ``apikey``
                        header with the local anon key is required, and a request without an
                        Authorization header is sent with the anon key as its bearer token.
  GET  /dev-auth/health {"ok": true, "pid": ...}
  GET  /dev-auth/users  the seeded synthetic accounts that can sign in, with their role
  POST /dev-auth/token  {"email": ...} -> a session token for that seeded account

The token endpoint runs the real custom access token hook (private.hook_custom_access_token),
which records the user and resolves the role exactly as Supabase Auth does in production, then
signs the claims with the local JWT secret. It only issues tokens for synthetic accounts in the
seed's domain, and refuses to run against a database that holds any lead that is not synthetic.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devjwt  # noqa: E402

CONFIG: dict = {}
TOKEN_TTL_S = 3600
NO_ROLE_EMAIL = "synthetic.norole@{domain}"
EMAIL_RE = re.compile(r"^synthetic\.[a-z0-9.]{1,40}@[a-z0-9.-]{1,60}$")
FORWARD_REQUEST_HEADERS = {
    "accept", "accept-profile", "authorization", "content-profile", "content-type", "prefer", "range",
    "range-unit", "x-client-info",
}
DROP_RESPONSE_HEADERS = {"connection", "transfer-encoding", "keep-alive", "server", "date", "content-length"}
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "authorization, apikey, content-type, content-profile, accept-profile, "
                                    "prefer, range, range-unit, x-client-info",
    "Access-Control-Expose-Headers": "content-range, content-profile",
    "Access-Control-Max-Age": "600",
}
ROLE_ORDER = {"pa": 1, "manager": 2, "leadership": 3, "admin": 4, "none": 5}


def connect():
    import psycopg

    return psycopg.connect(CONFIG["database_url"], autocommit=True)


def guard_synthetic() -> None:
    with connect() as conn:
        real = conn.execute("select count(*) from private.lead where lead_id not like 'SYN-%'").fetchone()[0]
    if real:
        raise SystemExit(f"gateway: refusing to run, the database holds {real} leads that are not synthetic")


def seeded_users() -> list[dict]:
    domain = CONFIG["domain"]
    pattern = f"synthetic.%@{domain}"
    with connect() as conn:
        rows = conn.execute(
            """
            with emails as (
              select p.email, p.name, p.pod from private.person p where p.email like %(p)s
              union
              select a.email, null, null from private.leadership_allowlist a where a.email like %(p)s
              union
              select a.email, null, null from private.admin_email a where a.email like %(p)s
              union
              select %(none)s, null, null
            )
            select e.email, max(e.name), max(e.pod), (private.resolve_role(e.email)).app_role
            from emails e
            group by e.email
            """,
            {"p": pattern, "none": NO_ROLE_EMAIL.format(domain=domain)},
        ).fetchall()
    users = [{"email": r[0], "name": r[1], "pod": r[2], "role": r[3] or "none"} for r in rows]
    users.sort(key=lambda u: (ROLE_ORDER.get(u["role"], 9), u["email"]))
    return users


def user_id_for(email: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"persona-hub-devstack/{email}"))


def issue_token(email: str) -> dict:
    email = email.strip().lower()
    if not EMAIL_RE.match(email) or not email.endswith("@" + CONFIG["domain"]):
        raise ValueError("only seeded synthetic accounts can sign in here")
    if email not in {u["email"] for u in seeded_users()}:
        raise ValueError("no seeded account has that email")
    uid = user_id_for(email)
    event = {
        "user_id": uid,
        "claims": {"sub": uid, "email": email, "role": "authenticated", "aud": "authenticated"},
        "authentication_method": "password",
    }
    with connect() as conn:
        result = conn.execute("select private.hook_custom_access_token(%s::jsonb)", [json.dumps(event)]).fetchone()[0]
    now = int(time.time())
    claims = dict(result["claims"])
    claims.update({"iss": "persona-hub-devstack", "iat": now, "exp": now + TOKEN_TTL_S,
                   "session_id": str(uuid.uuid4())})
    token = devjwt.sign(claims, CONFIG["jwt_secret"])
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": TOKEN_TTL_S,
        "expires_at": now + TOKEN_TTL_S,
        "user": {"id": uid, "email": email, "app_role": claims.get("app_role")},
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "persona-hub-devstack"

    def log_message(self, fmt: str, *args) -> None:  # quieter than the default
        if os.environ.get("HUB_DEVSTACK_VERBOSE"):
            super().log_message(fmt, *args)

    # -- helpers -----------------------------------------------------------
    def _send(self, status: int, body: bytes, headers: dict | None = None) -> None:
        self.send_response(status)
        for key, value in {**CORS_HEADERS, **(headers or {})}.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"})

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    # -- routes ------------------------------------------------------------
    def do_OPTIONS(self) -> None:
        self._send(204, b"")

    def do_GET(self) -> None:
        self._route()

    def do_POST(self) -> None:
        self._route()

    def do_PATCH(self) -> None:
        self._route()

    def do_DELETE(self) -> None:
        self._route()

    def _route(self) -> None:
        path = urlsplit(self.path).path
        try:
            if path.startswith("/rest/v1/") or path == "/rest/v1":
                self._proxy()
            elif path == "/dev-auth/health":
                self._json(200, {"ok": True, "pid": os.getpid()})
            elif path == "/dev-auth/users" and self.command == "GET":
                self._json(200, {"users": seeded_users()})
            elif path == "/dev-auth/token" and self.command == "POST":
                try:
                    payload = json.loads(self._body() or b"{}")
                    self._json(200, issue_token(str(payload.get("email") or "")))
                except ValueError as exc:
                    self._json(400, {"error": "invalid_request", "message": str(exc)})
            else:
                self._json(404, {"error": "not_found"})
        except Exception as exc:  # keep serving; report the failure to the caller
            self._json(502, {"error": "gateway_error", "message": type(exc).__name__})

    def _proxy(self) -> None:
        if self.headers.get("apikey") != CONFIG["anon_key"]:
            self._json(401, {"message": "No API key found in request"})
            return
        target = urlsplit(CONFIG["postgrest"])
        upstream_path = self.path[len("/rest/v1"):] or "/"
        headers = {k: v for k, v in self.headers.items() if k.lower() in FORWARD_REQUEST_HEADERS}
        if not any(k.lower() == "authorization" for k in headers):
            headers["Authorization"] = f"Bearer {CONFIG['anon_key']}"
        body = self._body() if self.command in ("POST", "PATCH", "DELETE") else None
        conn = http.client.HTTPConnection(target.hostname, target.port, timeout=60)
        try:
            conn.request(self.command, upstream_path, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read()
            out = {k: v for k, v in response.getheaders() if k.lower() not in DROP_RESPONSE_HEADERS}
            self._send(response.status, data, out)
        except OSError:
            self._json(503, {"message": "PostgREST is not reachable"})
        finally:
            conn.close()


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: gateway.py <config.json>", file=sys.stderr)
        return 2
    CONFIG.update(json.loads(Path(argv[0]).read_text(encoding="utf-8")))
    guard_synthetic()
    class Server(ThreadingHTTPServer):
        # The default listen backlog (5) refuses connections when a browser and tests open many at once.
        request_queue_size = 128
        daemon_threads = True

    server = Server(("127.0.0.1", int(CONFIG["port"])), Handler)
    print(f"gateway: listening on http://127.0.0.1:{CONFIG['port']}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
