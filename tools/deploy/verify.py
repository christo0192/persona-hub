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
    a schema or extension that is not there has nothing to reach). An object counts only when the
    role also has usage on the object's schema (PostgreSQL's own rule). One exception is accepted:
    pg_net's platform defaults (objects in schema `net` that the platform's own role owns and
    granted, which the migration role cannot revoke), and only when the HTTP checks below ran in
    the same run and the API refused schema `net`; with --skip-http they fail
    (docs/runbooks/alerts.md, "The monitor's schedule")
HTTP checks (SUPABASE_URL, SUPABASE_ANON_KEY; skipped with --skip-http):
  - an unsigned request to an `api` function is refused (401 or 403)
  - the schemas `private`, `public`, `net`, `cron`, `vault` and `extensions` are not exposed by
    the API (406, PGRST106), each on its own line
  - an anon `rpc` call into schema `net` is refused the same way (the function named,
    net.check_worker_is_up, sends nothing anywhere even if a call were let through)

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


@dataclass(frozen=True)
class Check:
    """One line of the report. `detail` is shown when the check fails, `note` when it passes."""

    name: str
    ok: bool
    detail: str = ""
    note: str = ""


# The HTTP client's schema: the only place where an object can be a "platform default" (below).
PLATFORM_DEFAULT_SCHEMA = "net"
# This project's roles: the API roles, the roles PostgREST and the worker use. An object owned or
# a grant given by one of them (or by the connected role, or by any role whose rights it inherits)
# is ours, so never a platform default.
OUR_ROLES = (*API_ROLES, "service_role", "authenticator", "hub_api", "hub_worker")
# The privileges that make each kind of object usable (as in the has_*_privilege calls below).
REACH_PRIVILEGES = {
    "schema": ("USAGE", "CREATE"),
    "function": ("EXECUTE",),
    "table": ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    "sequence": ("USAGE", "SELECT", "UPDATE"),
}

# What `anon` and `authenticated` hold a privilege on there, one row per role and object:
#   role, kind (schema, function, table or sequence), name (schema-qualified and quoted for reuse
#   in a statement), schema (the object's schema, unquoted; for a schema its own name),
#   schema_usage (the role has usage on that schema), owner_ours, grants, foreign_grants.
# An object counts when it is in one of EXTENSION_SCHEMAS or belongs to one of EXTENSIONS wherever
# it lives. Trigger and event-trigger functions are left out as in the anon check (they cannot be
# called). A schema is listed only when the role may use it (USAGE or CREATE).
#
# Why schema usage matters: PostgreSQL resolves a schema-qualified name only for a role that has
# usage on the schema, so EXECUTE or SELECT on an object in a schema the role cannot use gives that
# role nothing. That is PostgreSQL's own rule, not a loophole; a hosted pg_cron, for example, keeps
# PUBLIC grants on objects in schema `cron`, which the API roles have no usage on.
#
# `grants` counts the ACL entries that give the role one of REACH_PRIVILEGES on the object: to the
# role itself, to PUBLIC, or to a role whose rights it inherits (a missing ACL is the object's
# default one, read with acldefault, whose grantor is the owner). `foreign_grants` counts those
# whose grantor is not ours, and `owner_ours` says the owner is ours, where ours is OUR_ROLES, the
# connected role and every role whose rights it inherits (a superuser inherits every role).
# aclexplode gives the grantor of each entry, which has_*_privilege cannot.
EXTENSION_REACH_SQL = """
with r as (
  select oid, rolname from pg_catalog.pg_roles where rolname = any(%(roles)s)
), ours as (
  select oid from pg_catalog.pg_roles
   where rolname = any(%(ours)s) or pg_catalog.pg_has_role(current_user, oid, 'USAGE')
), member as (
  select d.classid, d.objid
    from pg_catalog.pg_depend d join pg_catalog.pg_extension e on e.oid = d.refobjid
   where d.refclassid = 'pg_catalog.pg_extension'::pg_catalog.regclass and d.deptype = 'e'
     and e.extname = any(%(extensions)s)
), obj as (
  select 'schema'::text as kind, n.oid as nsp, pg_catalog.quote_ident(n.nspname) as name, n.nspowner as owner,
         coalesce(n.nspacl, pg_catalog.acldefault('n'::"char", n.nspowner)) as acl, n.oid as id
    from pg_catalog.pg_namespace n
   where n.nspname = any(%(schemas)s) or exists (select 1 from member m
           where m.classid = 'pg_catalog.pg_namespace'::pg_catalog.regclass and m.objid = n.oid)
  union all
  select 'function', p.pronamespace,
         pg_catalog.quote_ident(n.nspname) || '.' || pg_catalog.quote_ident(p.proname)
         || '(' || pg_catalog.pg_get_function_identity_arguments(p.oid) || ')',
         p.proowner, coalesce(p.proacl, pg_catalog.acldefault('f'::"char", p.proowner)), p.oid
    from pg_catalog.pg_proc p join pg_catalog.pg_namespace n on n.oid = p.pronamespace
   where (n.nspname = any(%(schemas)s) or exists (select 1 from member m
            where m.classid = 'pg_catalog.pg_proc'::pg_catalog.regclass and m.objid = p.oid))
     and p.prorettype not in ('pg_catalog.trigger'::pg_catalog.regtype,
                              'pg_catalog.event_trigger'::pg_catalog.regtype)
  union all
  select case when c.relkind = 'S' then 'sequence' else 'table' end, c.relnamespace,
         pg_catalog.quote_ident(n.nspname) || '.' || pg_catalog.quote_ident(c.relname),
         c.relowner,
         coalesce(c.relacl, pg_catalog.acldefault(case when c.relkind = 'S' then 's' else 'r' end::"char",
                                                  c.relowner)), c.oid
    from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid = c.relnamespace
   where (n.nspname = any(%(schemas)s) or exists (select 1 from member m
            where m.classid = 'pg_catalog.pg_class'::pg_catalog.regclass and m.objid = c.oid))
     and c.relkind in ('r', 'p', 'v', 'm', 'f', 'S')
)
select r.rolname::text, o.kind, o.name, s.nspname::text,
       pg_catalog.has_schema_privilege(r.oid, o.nsp, 'USAGE'),
       exists (select 1 from ours where ours.oid = o.owner),
       g.grants, g.foreign_grants
  from r cross join obj o join pg_catalog.pg_namespace s on s.oid = o.nsp
  cross join lateral (
    select count(*)::int as grants,
           count(*) filter (where not exists (select 1 from ours where ours.oid = a.grantor))::int
             as foreign_grants
      from pg_catalog.aclexplode(o.acl) a
     where a.privilege_type = any(case o.kind when 'schema' then %(schema_privileges)s::text[]
                                              when 'function' then %(function_privileges)s::text[]
                                              when 'table' then %(table_privileges)s::text[]
                                              else %(sequence_privileges)s::text[] end)
       and case when a.grantee = 0 then true
                else a.grantee = r.oid or pg_catalog.pg_has_role(r.oid, a.grantee, 'USAGE') end
  ) g
 where case o.kind
         when 'schema' then pg_catalog.has_schema_privilege(r.oid, o.id, 'USAGE, CREATE')
         when 'function' then pg_catalog.has_function_privilege(r.oid, o.id, 'EXECUTE')
         when 'sequence' then pg_catalog.has_sequence_privilege(r.oid, o.id, 'USAGE, SELECT, UPDATE')
         else pg_catalog.has_table_privilege(r.oid, o.id,
                                             'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
       end
order by 1, 2, 3
"""


@dataclass(frozen=True)
class Reach:
    """One object an API role holds a privilege on (a row of EXTENSION_REACH_SQL)."""

    role: str
    kind: str
    name: str
    schema: str
    schema_usage: bool
    owner_ours: bool
    grants: int
    foreign_grants: int

    @property
    def reachable(self) -> bool:
        """Usable by the role: a schema it may use, or an object in a schema it has usage on."""
        return self.kind == "schema" or self.schema_usage

    @property
    def platform_default(self) -> bool:
        """In the HTTP client's schema, owned by a role that is not ours, and reachable only
        through grants that a role that is not ours gave (so the migration role cannot revoke
        them). No grant at all (reachable through ownership or membership) is never a default."""
        return (self.schema == PLATFORM_DEFAULT_SCHEMA and not self.owner_ours
                and self.grants > 0 and self.foreign_grants == self.grants)

    def label(self) -> str:
        return f"{self.role}: {self.kind} {self.name}"


def extension_reach(rows: Callable[..., list[tuple]]) -> list[Reach]:
    """Every object of the scheduler, the HTTP client or the vault that an API role can reach
    (holds a privilege on AND, for an object in a schema, has usage on that schema).
    `rows(sql, params)` runs one query and returns its rows."""
    params = {"roles": list(API_ROLES), "schemas": list(EXTENSION_SCHEMAS), "extensions": list(EXTENSIONS),
              "ours": list(OUR_ROLES),
              **{f"{kind}_privileges": list(privs) for kind, privs in REACH_PRIVILEGES.items()}}
    found = [Reach(str(role), str(kind), str(name), str(schema), bool(usage), bool(owner_ours), int(grants or 0),
                   int(foreign or 0))
             for role, kind, name, schema, usage, owner_ours, grants, foreign in rows(EXTENSION_REACH_SQL, params)]
    return [r for r in found if r.reachable]


def split_reach(reach: Iterable[Reach], allowed: Iterable[str] = ()) -> tuple[list[Reach], list[Reach]]:
    """(open, platform defaults): what an API role can reach, apart from functions exempted with
    --allow-anon-function, split into what must be closed and pg_net's platform defaults."""
    exempt = set(allowed)
    kept = [r for r in reach if not (r.kind == "function" and r.name.split("(", 1)[0] in exempt)]
    return [r for r in kept if not r.platform_default], [r for r in kept if r.platform_default]


def _objects(reach: Iterable[Reach]) -> int:
    return len({(r.kind, r.name) for r in reach})


def _listed(labels: list[str]) -> str:
    return ", ".join(labels[:20]) + (f" (and {len(labels) - 20} more)" if len(labels) > 20 else "")


EXTENSION_CHECK = "anon and authenticated cannot reach pg_cron, pg_net or the vault"


def extension_check(reach: Iterable[Reach], allowed: Iterable[str] = (), api_refuses_net: bool | None = None) -> Check:
    """The extension check's line. `api_refuses_net`: None when the HTTP checks did not run in this
    run, else whether they found schema `net` refused by the API. Platform defaults pass only on
    True (fail closed); everything else that is open always fails."""
    open_, defaults = split_reach(reach, allowed)
    n = _objects(defaults)
    if not open_ and (not defaults or api_refuses_net is True):
        note = f"{n} pg_net platform defaults, not revocable; the API refuses the schema" if defaults else ""
        return Check(EXTENSION_CHECK, True, note=note)
    parts = []
    if open_:
        parts.append(_listed([r.label() for r in open_]))
    if defaults and api_refuses_net is True:
        parts[-1] += f" ({n} pg_net platform defaults accepted besides: the API refuses the schema)"
    elif defaults:
        why = ("the API check did not run (--skip-http)" if api_refuses_net is None
               else "the API check did not find schema net refused")
        parts.append(f"{n} pg_net platform defaults not accepted, {why}: "
                     + _listed([r.label() for r in defaults]))
    return Check(EXTENSION_CHECK, False, "; ".join(parts))


def _names(rows: Iterable[tuple]) -> list[str]:
    return [str(r[0]) for r in rows]


def database_checks(conn, allow_anon: Iterable[str] = (), api_refuses_net: bool | None = None) -> list[Check]:
    """The database checks. `api_refuses_net` is what the HTTP checks of the same run found about
    schema `net` (None: they did not run); see extension_check."""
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

    out.append(extension_check(extension_reach(q), allowed, api_refuses_net))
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


# Schemas the API must refuse (it exposes only `api` and `app`): checked one line each.
UNEXPOSED_SCHEMAS = ("private", "public", "net", "cron", "vault", "extensions")
# A function of pg_net that only reports whether its background worker runs: the rpc check names
# it so that even an API that let the call through would send nothing anywhere.
NET_RPC_FUNCTION = "check_worker_is_up"
NET_RPC_CHECK = f"anon rpc call into schema net (net.{NET_RPC_FUNCTION}) is refused by the API"
# The HTTP checks that must pass in the same run for pg_net's platform defaults to be accepted.
NET_API_CHECKS = (f"schema {PLATFORM_DEFAULT_SCHEMA} is not exposed by the API", NET_RPC_CHECK)


def _answer(call, *args) -> tuple[HttpResult | None, str]:
    """One request; a request that got no answer (network, DNS, TLS, timeout) is a failed check
    with the error's type, never a crash that would hide the other lines."""
    try:
        r = call(*args)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, f"no answer ({type(e).__name__})"
    return r, f"HTTP {r.status} {r.code}".strip()


def _refused(r: HttpResult | None) -> bool:
    return r is not None and (r.status == 406 or r.code == "PGRST106")


def http_checks(base: str, anon_key: str, call=http_call) -> list[Check]:
    out: list[Check] = []
    r, said = _answer(call, base, anon_key, "POST", "/rest/v1/rpc/data_freshness", {"Content-Profile": "api"}, {})
    out.append(Check("unsigned call to api.data_freshness is refused", r is not None and r.status in (401, 403), said))
    for schema in UNEXPOSED_SCHEMAS:
        r, said = _answer(call, base, anon_key, "GET", "/rest/v1/lead?select=lead_id&limit=1",
                          {"Accept-Profile": schema})
        out.append(Check(f"schema {schema} is not exposed by the API", _refused(r), said))
    r, said = _answer(call, base, anon_key, "POST", f"/rest/v1/rpc/{NET_RPC_FUNCTION}", {"Content-Profile": "net"}, {})
    out.append(Check(NET_RPC_CHECK, _refused(r), said))
    return out


def api_refuses_net(http: Iterable[Check]) -> bool:
    """Did every HTTP check about schema `net` run and pass?"""
    passed = {c.name for c in http if c.ok}
    return all(name in passed for name in NET_API_CHECKS)


def report(checks: list[Check], out=print) -> int:
    for c in checks:
        extra = (f"  [{c.detail}]" if c.detail and not c.ok else "") + (f"  ({c.note})" if c.note and c.ok else "")
        out(f"{'PASS' if c.ok else 'FAIL'}  {c.name}" + extra)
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
        http: list[Check] = []
        # The HTTP checks run first (their lines are printed last): the extension check accepts
        # pg_net's platform defaults only when they found schema net refused in this same run.
        if not args.skip_http:
            deploylib.require(env, "SUPABASE_URL", "SUPABASE_ANON_KEY")
            base = env["SUPABASE_URL"].strip().rstrip("/")
            if not args.local:
                deploylib.require(env, "SUPABASE_PROJECT_REF")
                if base != f"https://{env['SUPABASE_PROJECT_REF']}.supabase.co":
                    raise ToolError("REFUSED: SUPABASE_URL is not the expected project's https://<ref>.supabase.co")
            http = http_checks(base, env["SUPABASE_ANON_KEY"])
        if not args.skip_db:
            conn = deploylib.connect_from_env(env, local=args.local, autocommit=True)
            try:
                conn.execute("set default_transaction_read_only = on")
                checks += database_checks(conn, args.allow_anon_function,
                                          None if args.skip_http else api_refuses_net(http))
            finally:
                conn.close()
        checks += http
        if not checks:
            raise ToolError("nothing to check (both --skip-db and --skip-http)")
        return report(checks)
    except ToolError as e:
        return deploylib.fail(deploylib.mask(str(e), hidden))
    except Exception as e:
        return deploylib.fail("failed: " + deploylib.describe_error(e, hidden))


if __name__ == "__main__":
    sys.exit(main())
