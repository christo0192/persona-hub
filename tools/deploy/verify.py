"""The closed-door checks: what must be true of a database before and after every deploy.

usage:
  python tools/deploy/verify.py --env-file <path> [--skip-http] [--allow-anon-function api.<name>]

Database checks (SUPABASE_DB_URL, SUPABASE_PROJECT_REF; `--local` for a local database):
  - no function in the app's schemas (api, app, private, worker, public) is executable by `anon`
    (trigger and event-trigger functions are not counted: they cannot be called directly)
  - every table in those schemas has row-level security on
  - every `api` function is security definer with a pinned search_path
  - `anon` and `authenticated` have no usage on schema `private`
  - the worker role is not a superuser, cannot bypass row-level security and is no member of hub_api
  - `anon` and `authenticated` can reach nothing of the scheduler, the HTTP client and the vault:
    no usage on schemas `cron`, `net`, `vault`, no function they may execute and no table, view or
    sequence they hold any privilege on, there or anywhere else among the objects of the
    extensions pg_cron, pg_net and supabase_vault (trigger functions are not counted, as above;
    a schema or extension that is not there has nothing to reach)
HTTP checks (SUPABASE_URL, SUPABASE_ANON_KEY; skipped with --skip-http):
  - an unsigned request to an `api` function is refused (401 or 403)
  - schema `private` is not exposed by the API (406, PGRST106)
  - schema `public` is not exposed either

Prints one PASS or FAIL line per check (names of functions and tables only, never data or
secrets) and exits 1 when any check fails. `--allow-anon-function` names one function that may
be executable by `anon` (for a reviewed exception; in the extension check it exempts that
function for `anon` and `authenticated`, nothing else); there is none, and the data-age alerts
deliberately need none (they come from the worker's /healthz, docs/runbooks/alerts.md).
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

import deploylib
from deploylib import ToolError

APP_SCHEMAS = ("api", "app", "private", "worker", "public")

# The scheduler (pg_cron), the HTTP client (pg_net) and the vault (supabase_vault): schemas and
# extensions whose objects no API role may reach (tools/deploy/monitor_schedule.py uses them).
EXTENSION_SCHEMAS = ("cron", "net", "vault")
EXTENSIONS = ("pg_cron", "pg_net", "supabase_vault")
API_ROLES = ("anon", "authenticated")

# What `anon` and `authenticated` can reach there: (role, kind, name) with kind schema, function,
# table or sequence, and the name schema-qualified and quoted for reuse in a statement. An object
# counts when it is in one of EXTENSION_SCHEMAS or belongs to one of EXTENSIONS wherever it lives.
# Trigger and event-trigger functions are left out as in the anon check (they cannot be called).
EXTENSION_REACH_SQL = """
with r as (
  select oid, rolname from pg_catalog.pg_roles where rolname = any(%(roles)s)
), member as (
  select d.classid, d.objid
    from pg_catalog.pg_depend d join pg_catalog.pg_extension e on e.oid = d.refobjid
   where d.refclassid = 'pg_catalog.pg_extension'::pg_catalog.regclass and d.deptype = 'e'
     and e.extname = any(%(extensions)s)
)
select r.rolname::text, 'schema', pg_catalog.quote_ident(n.nspname)
  from r cross join pg_catalog.pg_namespace n
 where (n.nspname = any(%(schemas)s) or exists (select 1 from member m
          where m.classid = 'pg_catalog.pg_namespace'::pg_catalog.regclass and m.objid = n.oid))
   and pg_catalog.has_schema_privilege(r.oid, n.oid, 'USAGE, CREATE')
union all
select r.rolname::text, 'function', pg_catalog.quote_ident(n.nspname) || '.' || pg_catalog.quote_ident(p.proname)
       || '(' || pg_catalog.pg_get_function_identity_arguments(p.oid) || ')'
  from r cross join pg_catalog.pg_proc p join pg_catalog.pg_namespace n on n.oid = p.pronamespace
 where (n.nspname = any(%(schemas)s) or exists (select 1 from member m
          where m.classid = 'pg_catalog.pg_proc'::pg_catalog.regclass and m.objid = p.oid))
   and p.prorettype not in ('pg_catalog.trigger'::pg_catalog.regtype, 'pg_catalog.event_trigger'::pg_catalog.regtype)
   and pg_catalog.has_function_privilege(r.oid, p.oid, 'EXECUTE')
union all
select r.rolname::text, case when c.relkind = 'S' then 'sequence' else 'table' end,
       pg_catalog.quote_ident(n.nspname) || '.' || pg_catalog.quote_ident(c.relname)
  from r cross join pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid = c.relnamespace
 where (n.nspname = any(%(schemas)s) or exists (select 1 from member m
          where m.classid = 'pg_catalog.pg_class'::pg_catalog.regclass and m.objid = c.oid))
   and c.relkind in ('r', 'p', 'v', 'm', 'f', 'S')
   and case when c.relkind = 'S'
            then pg_catalog.has_sequence_privilege(r.oid, c.oid, 'USAGE, SELECT, UPDATE')
            else pg_catalog.has_table_privilege(r.oid, c.oid,
                                                'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
       end
order by 1, 2, 3
"""


def extension_reach(rows: Callable[..., list[tuple]]) -> list[tuple[str, str, str]]:
    """(role, kind, name) of every object of the scheduler, the HTTP client or the vault that an
    API role can reach. `rows(sql, params)` runs one query and returns its rows."""
    params = {"roles": list(API_ROLES), "schemas": list(EXTENSION_SCHEMAS), "extensions": list(EXTENSIONS)}
    return [(str(a), str(b), str(c)) for a, b, c in rows(EXTENSION_REACH_SQL, params)]


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""


def _names(rows: Iterable[tuple]) -> list[str]:
    return [str(r[0]) for r in rows]


def database_checks(conn, allow_anon: Iterable[str] = ()) -> list[Check]:
    allowed = set(allow_anon)
    q: Callable[..., list[tuple]] = lambda sql, params=None: conn.execute(sql, params).fetchall()  # noqa: E731
    out: list[Check] = []

    # Functions returning `trigger` or `event_trigger` are left out: PostgreSQL refuses to call
    # them directly ("trigger functions can only be called as triggers"), so EXECUTE on one gives
    # a caller nothing. A hosted Supabase project has such an event-trigger function of its own in
    # `public` with the default EXECUTE for anon. The two types are resolved by their
    # schema-qualified names in pg_catalog, so an object of the same name elsewhere cannot stand in.
    rows = q(
        "select n.nspname || '.' || p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')' "
        "from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
        "where n.nspname = any(%s) and has_function_privilege('anon', p.oid, 'execute') "
        "and p.prorettype not in ('pg_catalog.trigger'::pg_catalog.regtype, "
        "'pg_catalog.event_trigger'::pg_catalog.regtype) order by 1",
        [list(APP_SCHEMAS)],
    )
    bad = [n for n in _names(rows) if n.split("(", 1)[0] not in allowed]
    out.append(Check("no function executable by anon", not bad,
                     ", ".join(bad[:20]) + " (trigger functions are not counted)" if bad else ""))

    rows = q(
        "select n.nspname || '.' || c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
        "where n.nspname = any(%s) and c.relkind in ('r', 'p') and not c.relrowsecurity order by 1",
        [list(APP_SCHEMAS)],
    )
    out.append(Check("row-level security on every table", not rows, ", ".join(_names(rows)[:20])))

    rows = q(
        "select p.proname from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
        "where n.nspname = 'api' and (not p.prosecdef or p.proconfig is null or not exists ("
        "  select 1 from unnest(p.proconfig) c where c in ('search_path=', 'search_path=\"\"'))) order by 1"
    )
    out.append(Check("api functions are security definer with an empty search_path", not rows,
                     ", ".join(_names(rows)[:20])))

    rows = q(
        "select r.rolname from pg_roles r where r.rolname in ('anon', 'authenticated') "
        "and has_schema_privilege(r.rolname, 'private', 'usage') order by 1"
    ) if q("select to_regnamespace('private') is not null")[0][0] else [("schema private is missing",)]
    out.append(Check("anon and authenticated cannot use schema private", not rows, ", ".join(_names(rows))))

    rows = q(
        "select r.rolsuper, r.rolbypassrls, pg_has_role(r.oid, 'hub_api', 'member') "
        "from pg_roles r where r.rolname = 'hub_worker'"
    ) if q("select count(*) from pg_roles where rolname in ('hub_worker', 'hub_api')")[0][0] == 2 else []
    worker_ok = bool(rows) and not any(rows[0])
    out.append(Check("worker role is plain (no superuser, no bypassrls, not in hub_api)", worker_ok,
                     "" if worker_ok else "hub_worker or hub_api is missing, or hub_worker has extra rights"))

    reach = [f"{role}: {kind} {name}" for role, kind, name in extension_reach(q)
             if not (kind == "function" and name.split("(", 1)[0] in allowed)]
    out.append(Check("anon and authenticated cannot reach pg_cron, pg_net or the vault", not reach,
                     ", ".join(reach[:20]) + (f" (and {len(reach) - 20} more)" if len(reach) > 20 else "")))
    return out


@dataclass(frozen=True)
class HttpResult:
    status: int
    code: str


def http_call(base: str, anon_key: str, method: str, path: str, headers: Mapping[str, str],
              body: object | None = None, timeout: float = 30.0) -> HttpResult:
    """Status and PostgREST error code of one request with only the anon key (no user token)."""
    h = {"apikey": anon_key, "Authorization": "Bearer " + anon_key, "Content-Type": "application/json",
         "User-Agent": deploylib.USER_AGENT, **headers}
    req = urllib.request.Request(base.rstrip("/") + path, method=method, headers=h,  # noqa: S310
                                 data=None if body is None else json.dumps(body).encode("utf-8"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed project URL
            return HttpResult(r.status, "")
    except urllib.error.HTTPError as e:
        try:
            code = str(json.loads(e.read().decode("utf-8", "replace")).get("code", ""))
        except (ValueError, AttributeError):
            code = ""
        return HttpResult(e.code, code[:20])


def http_checks(base: str, anon_key: str, call=http_call) -> list[Check]:
    out: list[Check] = []
    r = call(base, anon_key, "POST", "/rest/v1/rpc/data_freshness", {"Content-Profile": "api"}, {})
    out.append(Check("unsigned call to api.data_freshness is refused", r.status in (401, 403),
                     f"HTTP {r.status} {r.code}".strip()))
    for schema in ("private", "public"):
        r = call(base, anon_key, "GET", "/rest/v1/lead?select=lead_id&limit=1", {"Accept-Profile": schema})
        refused = r.status == 406 or r.code == "PGRST106"
        out.append(Check(f"schema {schema} is not exposed by the API", refused, f"HTTP {r.status} {r.code}".strip()))
    return out


def report(checks: list[Check], out=print) -> int:
    for c in checks:
        out(f"{'PASS' if c.ok else 'FAIL'}  {c.name}" + (f"  [{c.detail}]" if c.detail and not c.ok else ""))
    failed = sum(not c.ok for c in checks)
    out(f"{len(checks) - failed} passed, {failed} failed")
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="verify.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--env-file", required=True)
    p.add_argument("--local", action="store_true", help="allow only a local database (tests and CI)")
    p.add_argument("--skip-http", action="store_true", help="database checks only")
    p.add_argument("--skip-db", action="store_true", help="HTTP checks only")
    p.add_argument("--allow-anon-function", action="append", default=[], metavar="SCHEMA.NAME")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    hidden: list[str] = []
    try:
        env = deploylib.load_env(args.env_file)
        hidden = deploylib.secret_values(env)
        checks: list[Check] = []
        if not args.skip_db:
            conn = deploylib.connect_from_env(env, local=args.local, autocommit=True)
            try:
                conn.execute("set default_transaction_read_only = on")
                checks += database_checks(conn, args.allow_anon_function)
            finally:
                conn.close()
        if not args.skip_http:
            deploylib.require(env, "SUPABASE_URL", "SUPABASE_ANON_KEY")
            base = env["SUPABASE_URL"].strip().rstrip("/")
            if not args.local:
                deploylib.require(env, "SUPABASE_PROJECT_REF")
                if base != f"https://{env['SUPABASE_PROJECT_REF']}.supabase.co":
                    raise ToolError("REFUSED: SUPABASE_URL is not the expected project's https://<ref>.supabase.co")
            checks += http_checks(base, env["SUPABASE_ANON_KEY"])
        if not checks:
            raise ToolError("nothing to check (both --skip-db and --skip-http)")
        return report(checks)
    except ToolError as e:
        return deploylib.fail(deploylib.mask(str(e), hidden))
    except Exception as e:
        return deploylib.fail("failed: " + deploylib.describe_error(e, hidden))


if __name__ == "__main__":
    sys.exit(main())
