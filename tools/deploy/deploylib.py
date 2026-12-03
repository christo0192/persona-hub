"""Shared helpers of the deploy tools: env files, connection strings, the project-ref guard,
error masking and the Supabase Management API.

Rules every tool keeps:
- Inputs come from an env file whose path is given on the command line (never from the
  process environment, so a stray variable cannot point a tool at the wrong project).
- No secret is ever printed: errors are reduced to their type and a masked first line, and
  every known secret value (and anything shaped like a connection string or a password
  setting) is replaced with `<hidden>` before a line is shown.
- A hosted connection string is used only when it names the expected project ref.

Connection strings are split by hand, at the last `@`, because a database password may
contain `@`, `:` or `/`. Write the password exactly as it is, not percent-encoded.
"""

from __future__ import annotations

import json
import re
import ssl
import sys
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REF_RE = re.compile(r"[a-z0-9]{20}")
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
HIDDEN = "<hidden>"
MANAGEMENT_API = "https://api.supabase.com/v1"
USER_AGENT = "persona-hub-deploy-tools"

# Values of these env-file keys are secrets wherever they appear in a message.
SECRET_KEYS = (
    "SUPABASE_DB_URL",
    "SUPABASE_ACCESS_TOKEN",
    "SUPABASE_ANON_KEY",
    "HUB_WORKER_DB_PASSWORD",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "MONITOR_RUN_TOKEN",
)
_URL_LIKE = re.compile(r"postgres(?:ql)?://\S+", re.IGNORECASE)
_PASSWORD_SETTING = re.compile(r"(password\s*=\s*)\S+", re.IGNORECASE)
_BEARER = re.compile(r"(bearer\s+)\S+", re.IGNORECASE)


class ToolError(Exception):
    """A refusal or failure whose message is safe to print as it is."""


def load_env(path: str | Path) -> dict[str, str]:
    """`KEY=value` lines of an env file; blank lines and `#` comments are skipped, one pair of
    surrounding quotes is removed. Raises ToolError when the file cannot be read."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as e:
        raise ToolError(f"cannot read the env file {path} ({type(e).__name__})") from None
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def require(env: Mapping[str, str], *keys: str) -> None:
    missing = [k for k in keys if not env.get(k)]
    if missing:
        raise ToolError(f"missing in the env file: {', '.join(missing)}")


def set_env_values(path: str | Path, values: Mapping[str, str]) -> None:
    """Set `KEY=value` lines in an env file, replacing existing lines of those keys and
    appending the others. Other lines are kept as they are. Writes LF line endings."""
    p = Path(path)
    lines = p.read_text(encoding="utf-8-sig").splitlines() if p.exists() else []
    done: set[str] = set()
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in values:
            if key not in done:
                out.append(f"{key}={values[key]}")
                done.add(key)
            continue
        out.append(line)
    out.extend(f"{k}={v}" for k, v in values.items() if k not in done)
    p.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")
    try:
        p.chmod(0o600)
    except OSError:
        pass


@dataclass(frozen=True)
class DbUrl:
    user: str
    password: str
    host: str
    port: int
    dbname: str
    sslmode: str

    @property
    def is_local(self) -> bool:
        return self.host in LOCAL_HOSTS

    def connect_kwargs(self) -> dict[str, Any]:
        kw: dict[str, Any] = {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "dbname": self.dbname,
            "sslmode": self.sslmode,
        }
        if self.password:
            kw["password"] = self.password
        return kw


def parse_db_url(url: str) -> DbUrl:
    """Split `postgres[ql]://user[:password]@host[:port][/dbname][?sslmode=...]` by hand.

    The user part ends at the LAST `@`, so a password may hold `@`, `:` and `/`; the user name
    ends at the first `:`. Only `sslmode` is read from the query. sslmode defaults to `require`,
    or `prefer` for a local host. Raises ToolError (with no part of the URL in the message)."""
    m = re.match(r"(?i)postgres(?:ql)?://", url or "")
    if not m:
        raise ToolError("the connection string must start with postgresql:// or postgres://")
    rest = url[m.end():]
    if "@" not in rest:
        raise ToolError("the connection string has no user part (user@host)")
    userinfo, hostpart = rest.rsplit("@", 1)
    user, _, password = userinfo.partition(":")
    hostpart, _, query = hostpart.partition("?")
    hostport, _, dbname = hostpart.partition("/")
    if hostport.startswith("["):
        host, _, after = hostport[1:].partition("]")
        port_text = after[1:] if after.startswith(":") else ""
    else:
        host, _, port_text = hostport.partition(":")
    if not user or not host:
        raise ToolError("the connection string needs a user name and a host")
    try:
        port = int(port_text) if port_text else 5432
    except ValueError:
        raise ToolError("the connection string's port is not a number") from None
    if not 0 < port < 65536:
        raise ToolError("the connection string's port is out of range")
    params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
    sslmode = params.get("sslmode") or ("prefer" if host in LOCAL_HOSTS else "require")
    if sslmode not in ("disable", "allow", "prefer", "require", "verify-ca", "verify-full"):
        raise ToolError("the connection string's sslmode is not a libpq sslmode")
    return DbUrl(user, password, host, port, dbname or "postgres", sslmode)


def refs_named(db: DbUrl) -> set[str]:
    """Project refs a Supabase connection string names: the `.<ref>` suffix of a pooler user
    name (`postgres.<ref>`) and the ref label of a host (`db.<ref>.supabase.co`,
    `<ref>.supabase.co`)."""
    found: set[str] = set()
    if "." in db.user:
        tail = db.user.rsplit(".", 1)[1]
        if REF_RE.fullmatch(tail):
            found.add(tail)
    labels = db.host.lower().split(".")
    if db.host.lower().endswith(".supabase.co"):
        for label in labels[:-2]:
            if REF_RE.fullmatch(label):
                found.add(label)
    return found


def check_project_ref(db: DbUrl, expected_ref: str) -> None:
    """Refuse unless the connection string names `expected_ref` and no other project."""
    if not REF_RE.fullmatch(expected_ref or ""):
        raise ToolError("SUPABASE_PROJECT_REF must be the 20-character project ref")
    named = refs_named(db)
    if not named:
        raise ToolError("REFUSED: the connection string names no Supabase project ref")
    if named != {expected_ref}:
        raise ToolError("REFUSED: the connection string does not name the expected project ref")


def check_local(db: DbUrl) -> None:
    if not db.is_local:
        raise ToolError("REFUSED: --local works only with a connection string to 127.0.0.1 or localhost")


def secret_values(env: Mapping[str, str], extra: Iterable[str] = ()) -> list[str]:
    """Every value that must never be shown: the secret keys of the env file, the password of
    its connection string, and `extra`."""
    values = [env.get(k, "") for k in SECRET_KEYS]
    url = env.get("SUPABASE_DB_URL", "")
    if url:
        try:
            values.append(parse_db_url(url).password)
        except ToolError:
            pass
    values.extend(extra)
    return [v for v in values if v and len(v) >= 4]


def mask(text: str, secrets: Iterable[str], limit: int = 300) -> str:
    """`text` with every secret value replaced, connection strings, `password=...` settings and
    bearer tokens removed, cut to `limit` characters."""
    out = str(text)
    for s in sorted(set(secrets), key=len, reverse=True):
        out = out.replace(s, HIDDEN)
    out = _URL_LIKE.sub(HIDDEN, out)
    out = _PASSWORD_SETTING.sub(r"\1" + HIDDEN, out)
    out = _BEARER.sub(r"\1" + HIDDEN, out)
    return out[:limit]


def describe_error(e: BaseException, secrets: Iterable[str]) -> str:
    """`TypeName: first line` of an exception, masked. Never the whole message."""
    first = str(e).strip().splitlines()[0] if str(e).strip() else ""
    return f"{type(e).__name__}: {mask(first, secrets, 200)}" if first else type(e).__name__


def connect(db: DbUrl, secrets: Iterable[str], *, autocommit: bool = False, timeout: int = 20):
    """psycopg connection, with a masked message on failure."""
    import psycopg

    try:
        return psycopg.connect(connect_timeout=timeout, autocommit=autocommit, **db.connect_kwargs())
    except psycopg.Error as e:
        raise ToolError("cannot connect: " + describe_error(e, [*secrets, db.password])) from None


def connect_from_env(env: Mapping[str, str], *, local: bool, autocommit: bool = False):
    """Connect with SUPABASE_DB_URL after the project-ref guard (or the local-host guard)."""
    require(env, "SUPABASE_DB_URL")
    db = parse_db_url(env["SUPABASE_DB_URL"])
    if local:
        check_local(db)
    else:
        require(env, "SUPABASE_PROJECT_REF")
        check_project_ref(db, env["SUPABASE_PROJECT_REF"])
    return connect(db, secret_values(env), autocommit=autocommit)


class ManagementApi:
    """The few Supabase Management API calls the tools use. The token is sent only to
    api.supabase.com (or to `base` in tests) and never appears in what is returned."""

    def __init__(self, ref: str, token: str, *, base: str = MANAGEMENT_API, timeout: float = 40.0,
                 secrets: Iterable[str] = ()) -> None:
        if not REF_RE.fullmatch(ref or ""):
            raise ToolError("SUPABASE_PROJECT_REF must be the 20-character project ref")
        if not token:
            raise ToolError("SUPABASE_ACCESS_TOKEN is empty")
        self.base = f"{base.rstrip('/')}/projects/{ref}"
        self._token = token
        self._timeout = timeout
        self._secrets = [token, *secrets]

    def call(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> tuple[int, Any]:
        req = urllib.request.Request(  # noqa: S310 - fixed https base (a local stub in tests)
            self.base + path,
            method=method,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": "Bearer " + self._token,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout, context=ssl.create_default_context()) as r:  # noqa: S310
                raw = r.read().decode("utf-8", "replace")
                return r.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")
            return e.code, {"error": mask(text, self._secrets, 300)}
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise ToolError("Management API call failed: " + describe_error(e, self._secrets)) from None


def fail(message: str, code: int = 1) -> int:
    print(message, file=sys.stderr)
    return code
