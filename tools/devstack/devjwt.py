"""HS256 JSON Web Tokens for the local development stack (standard library only).

Only the dev stack uses this: the gateway signs a session token for a seeded synthetic user,
and devstack.py signs the local anon key. PostgREST checks both with the same local secret.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign(payload: dict, secret: str) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    head = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    body = _b64url(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))
    signing_input = f"{head}.{body}".encode("ascii")
    signature = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{head}.{body}.{_b64url(signature)}"


def anon_key(secret: str) -> str:
    """The local stand-in for a Supabase project's anon key (role anon, long-lived)."""
    now = int(time.time())
    return sign({"iss": "persona-hub-devstack", "role": "anon", "iat": now, "exp": now + 10 * 365 * 86400}, secret)
