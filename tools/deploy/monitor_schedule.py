"""Schedule the monitor's calls in the hosted database: pg_cron calls the Worker's `POST /run`.

usage:
  python tools/deploy/monitor_schedule.py --env-file <path> set [--dry-run] [--rotate-token]
  python tools/deploy/monitor_schedule.py --env-file <path> show
  python tools/deploy/monitor_schedule.py --env-file <path> remove [--dry-run]

Env file keys:
  SUPABASE_DB_URL, SUPABASE_PROJECT_REF   migration-role connection string and its project ref
  MONITOR_URL                             the monitor Worker's address, https, ending in /run
                                          (e.g. https://monitor.example.workers.dev/run)
  MONITOR_RUN_TOKEN                       the bearer token; generated when empty (or with
                                          --rotate-token) and written back here; the Worker's
                                          secret RUN_TOKEN must hold the same value

`set`, in one transaction: creates the extensions pg_cron and pg_net when missing; stores the URL
and the token in the Vault under fixed names (created, or updated when they differ); revokes from
`public`, `anon` and `authenticated` whatever of the scheduler, the HTTP client and the vault an
API role can reach (an object counts only when the role also has usage on its schema, as in
verify.py), then reports what stays: pg_net's platform defaults (granted by the platform's own
role, which this role cannot revoke) on one line with their count, recorded in
docs/runbooks/alerts.md, "The monitor's schedule", and anything else as NOT CLOSED (then it exits
2: verify.py fails until it is closed); schedules the job `persona-hub-monitor` at
`25,35 2-17 * * *` (UTC), whose command reads the URL and the token from the Vault when it runs
and calls `net.http_post` with the bearer header, an empty JSON body and a 20 second timeout; and
schedules `persona-hub-monitor-log-cleanup`, which deletes `cron.job_run_details` rows older than
14 days every day at 00:15 UTC. It changes nothing when nothing differs (a revoke that closes
nothing is attempted but not counted as a change), and rotates the token in the Vault when the env file's token changed.
Before it changes anything it reads the catalog and refuses when an extension, function, signature,
table or privilege it needs is missing, or when `cron.timezone` is not UTC/GMT.

`show`: the extensions and versions, what of them the API roles can still reach (one line), the
jobs, the last 10 runs of the monitor job, the last 10 HTTP results pg_net kept, and one line on
the last scheduled moment. Never a URL or the token.
`remove`: unschedules both jobs and deletes the two Vault entries; leaves the extensions.
`--dry-run` (set, remove): prints the statements, every secret replaced, without connecting.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import re
import secrets
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlsplit

import deploylib
import verify
from deploylib import HIDDEN, ToolError

MONITOR_JOB = "persona-hub-monitor"
CLEANUP_JOB = "persona-hub-monitor-log-cleanup"
# The same expression as CRON in deploy/cloudflare/cron/src/monitor.ts (a test compares them).
MONITOR_SCHEDULE = "25,35 2-17 * * *"
CLEANUP_SCHEDULE = "15 0 * * *"
KEEP_RUN_DAYS = 14
TIMEOUT_MS = 20000
URL_SECRET = "persona_hub_monitor_url"  # noqa: S105 - the name of a vault entry, not a secret
TOKEN_SECRET = "persona_hub_monitor_token"  # noqa: S105 - the name of a vault entry, not a secret
SECRET_DESCRIPTIONS = {
    URL_SECRET: "Persona Hub monitor: the Worker's POST /run address (monitor_schedule.py)",
    TOKEN_SECRET: "Persona Hub monitor: the token that POST /run must carry (monitor_schedule.py)",
}
EXTENSION_SCHEMA = {"pg_cron": "pg_catalog", "pg_net": "extensions"}
VAULT_EXTENSION = "supabase_vault"
UTC_ZONES = frozenset({"UTC", "GMT", "Etc/UTC", "Etc/GMT"})
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,256}")
# what `show` waits after a scheduled moment before judging it (the call is a second or two late)
SHOW_GRACE = timedelta(seconds=60)
# how long after a moment its run and its HTTP result may be stored and still count as its own
MOMENT_SLACK = timedelta(minutes=3)


# --- the statements (pure) -------------------------------------------------------------------


def monitor_command() -> str:
    """The monitor job's command. It holds no secret: the URL and the token are read from the
    Vault each time it runs. ('Bearer' || ' ' keeps the text free of a "Bearer <word>" pattern
    that the tools' masking would hide.)"""
    return (
        "select net.http_post("
        f"url := (select decrypted_secret from vault.decrypted_secrets where name = '{URL_SECRET}'), "
        "body := '{}'::jsonb, "
        "headers := jsonb_build_object('Content-Type', 'application/json', 'Authorization', 'Bearer' || ' ' || "
        f"(select decrypted_secret from vault.decrypted_secrets where name = '{TOKEN_SECRET}')), "
        f"timeout_milliseconds := {TIMEOUT_MS})"
    )


def cleanup_command() -> str:
    return (
        "delete from cron.job_run_details "
        f"where coalesce(end_time, start_time) < now() - interval '{KEEP_RUN_DAYS} days'"
    )


def desired_jobs() -> dict[str, tuple[str, str]]:
    """job name -> (schedule, command)."""
    return {
        MONITOR_JOB: (MONITOR_SCHEDULE, monitor_command()),
        CLEANUP_JOB: (CLEANUP_SCHEDULE, cleanup_command()),
    }


def sql_text(value: str) -> str:
    """A string as an SQL literal, for display only."""
    return "'" + value.replace("'", "''") + "'"


@dataclass(frozen=True)
class Step:
    """One statement. `params` are bound (never put into the text); `shown` is how each one is
    printed, with secrets as <hidden>. `when` says when a dry run's statement would run."""

    what: str
    sql: str
    params: tuple[Any, ...] = ()
    shown: tuple[str, ...] = ()
    when: str = ""

    def render(self) -> str:
        parts = self.sql.split("%s")
        if len(parts) - 1 != len(self.shown):
            raise ToolError("internal: a statement's shown parameters do not match its placeholders")
        out = parts[0]
        for value, rest in zip(self.shown, parts[1:], strict=True):
            out += value + rest
        return out


def extension_steps(installed: Mapping[str, str]) -> list[Step]:
    return [
        Step(f"created extension {name}", f"create extension if not exists {name} with schema {schema}",
             when=f"when {name} is not installed")
        for name, schema in EXTENSION_SCHEMA.items()
        if name not in installed
    ]


@dataclass(frozen=True)
class VaultEntry:
    id: str
    digest: str | None  # sha256 hex of the decrypted value, computed in the database


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def vault_steps(entries: Mapping[str, VaultEntry], url: str, token: str) -> list[Step]:
    """Create each entry that is missing, update each whose value differs; nothing otherwise."""
    out: list[Step] = []
    for name, value, shown in ((URL_SECRET, url, "<MONITOR_URL>"), (TOKEN_SECRET, token, HIDDEN)):
        desc = SECRET_DESCRIPTIONS[name]
        have = entries.get(name)
        if have is None:
            out.append(Step(f"vault: created {name}", "select vault.create_secret(%s, %s, %s)",
                            (value, name, desc), (shown, sql_text(name), sql_text(desc)),
                            when=f"when {name} is not in the vault"))
        elif have.digest != digest(value):
            what = "vault: token rotated" if name == TOKEN_SECRET else f"vault: updated {name}"
            out.append(Step(what, "select vault.update_secret(%s::uuid, %s, %s, %s)",
                            (have.id, value, name, desc), (sql_text(have.id), shown, sql_text(name), sql_text(desc)),
                            when=f"instead, when {name} is there with another value"))
    return out


_IDENT = r'(?:"(?:[^"]|"")+"|[a-z_][a-z0-9_$]*)'
_QUALIFIED = re.compile(rf"{_IDENT}(?:\.{_IDENT})?")
_FUNCTION = re.compile(rf"{_IDENT}\.{_IDENT}\([^;()]*\)")
_KIND_WORD = {"schema": "schema", "function": "function", "table": "table", "sequence": "sequence"}
REVOKE_FROM = "public, anon, authenticated"


REVOKE_WHEN = ("for each object anon or authenticated can reach (with usage on its schema; the query is "
               "verify.EXTENSION_REACH_SQL); what stays is reported after")


def revoke_steps(reach: Iterable[verify.Reach]) -> list[Step]:
    """One `revoke all ... from public, anon, authenticated` for each object an API role can
    reach (names as the catalog quoted them; anything else is refused, never run)."""
    out: list[Step] = []
    seen: set[tuple[str, str]] = set()
    for item in reach:
        kind, name = item.kind, item.name
        if (kind, name) in seen:
            continue
        seen.add((kind, name))
        pattern = _FUNCTION if kind == "function" else _QUALIFIED
        if kind not in _KIND_WORD or not pattern.fullmatch(name):
            raise ToolError("REFUSED: the catalog named an object the tool cannot quote safely")
        out.append(Step(f"revoked {kind} {name} from {REVOKE_FROM}",
                        f"revoke all on {_KIND_WORD[kind]} {name} from {REVOKE_FROM}", when=REVOKE_WHEN))
    return out


@dataclass(frozen=True)
class Job:
    schedule: str
    command: str
    active: bool


def job_steps(jobs: Mapping[str, Job]) -> list[Step]:
    """Schedule each job that is missing or differs (cron.schedule updates a job of that name)."""
    out: list[Step] = []
    for name, (schedule, command) in desired_jobs().items():
        have = jobs.get(name)
        if have is not None and have.schedule == schedule and have.command == command:
            continue
        out.append(Step(f"{'rescheduled' if have else 'scheduled'} {name} at {schedule} (UTC)",
                        "select cron.schedule(%s, %s, %s)", (name, schedule, command),
                        (sql_text(name), sql_text(schedule), sql_text(command)),
                        when=f"when {name} is missing or differs"))
    return out


def remove_steps(jobs: Iterable[str], entries: Iterable[str]) -> list[Step]:
    present_jobs, present_entries = set(jobs), set(entries)
    out = [Step(f"unscheduled {name}", "select cron.unschedule(%s)", (name,), (sql_text(name),),
                when=f"when {name} is scheduled")
           for name in (MONITOR_JOB, CLEANUP_JOB) if name in present_jobs]
    out += [Step(f"vault: deleted {name}", "delete from vault.secrets where name = %s", (name,), (sql_text(name),),
                 when=f"when {name} is in the vault")
            for name in (URL_SECRET, TOKEN_SECRET) if name in present_entries]
    return out


def dry_run_set() -> list[Step]:
    """Every statement `set` can run, in order, for a database where nothing exists yet (plus the
    update form of the vault entries). Revokes are only known from the catalog at run time. The
    values bound are never shown, so placeholders stand in for them here."""
    steps = extension_steps({})
    steps += vault_steps({}, "", "")
    steps += vault_steps({URL_SECRET: VaultEntry("<id>", None), TOKEN_SECRET: VaultEntry("<id>", None)}, "", "")
    steps.append(Step("revoke", "revoke all on <schema | function | table | sequence> <name> from "
                      + REVOKE_FROM, when=REVOKE_WHEN))
    steps += job_steps({})
    return steps


def print_steps(title: str, steps: list[Step], hidden: Iterable[str], out: Callable[[str], None] = print) -> None:
    out(title)
    for i, s in enumerate(steps, 1):
        text = s.render()
        line = f"{i:2}. [{s.when}] {text}" if s.when else f"{i:2}. {text}"
        out(deploylib.mask(line, hidden, limit=len(line) + 50))


# --- inputs ---------------------------------------------------------------------------------


def monitor_url(raw: str) -> str:
    """MONITOR_URL: an https address whose path ends in /run, with no user, query or fragment."""
    value = (raw or "").strip()
    if not value or len(value) > 2048 or any(c.isspace() for c in value):
        raise ToolError("MONITOR_URL must be the Worker's https address ending in /run")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ToolError("MONITOR_URL is not a URL") from None
    if parts.scheme != "https" or not parts.hostname or not parts.path.endswith("/run"):
        raise ToolError("MONITOR_URL must be an https:// address whose path ends in /run")
    if parts.username or parts.password or parts.query or parts.fragment or "@" in parts.netloc:
        raise ToolError("MONITOR_URL must be a plain address (no user, query or fragment)")
    if parts.hostname in ("localhost", "127.0.0.1", "::1") or port == 0:
        raise ToolError("MONITOR_URL must be the Worker's public address")
    return value


def check_token(token: str) -> str:
    if not TOKEN_RE.fullmatch(token or ""):
        raise ToolError("MONITOR_RUN_TOKEN must be 32 to 256 URL-safe characters (letters, digits, - and _); "
                        "empty it to have one generated")
    return token


def new_token() -> str:
    return secrets.token_urlsafe(32)  # 43 characters


# --- the catalog (read before anything changes) ---------------------------------------------


@dataclass(frozen=True)
class Function:
    argtypes: tuple[str, ...]
    argnames: tuple[str, ...]
    ndefaults: int
    executable: bool


@dataclass(frozen=True)
class Relation:
    columns: frozenset[str]
    can_select: bool
    can_delete: bool


@dataclass
class Catalog:
    available: dict[str, str] = field(default_factory=dict)
    installed: dict[str, str] = field(default_factory=dict)
    functions: dict[str, list[Function]] = field(default_factory=dict)
    relations: dict[str, Relation] = field(default_factory=dict)
    schema_usage: dict[str, bool] = field(default_factory=dict)
    roles: set[str] = field(default_factory=set)
    timezone: str | None = None
    cron_database: str | None = None
    database: str = ""


Q_AVAILABLE = "select name, default_version from pg_catalog.pg_available_extensions where name = any(%s)"
Q_INSTALLED = "select extname, extversion from pg_catalog.pg_extension where extname = any(%s)"
Q_FUNCTIONS = (
    "select n.nspname || '.' || p.proname, "
    "coalesce(pg_catalog.array_to_string(p.proargtypes::pg_catalog.regtype[], ','), ''), "
    "coalesce(pg_catalog.array_to_string(p.proargnames, ','), ''), p.pronargdefaults, "
    "pg_catalog.has_function_privilege(p.oid, 'EXECUTE') "
    "from pg_catalog.pg_proc p join pg_catalog.pg_namespace n on n.oid = p.pronamespace "
    "where n.nspname = any(%s)"
)
Q_RELATIONS = (
    "select n.nspname || '.' || c.relname, "
    "array(select a.attname::text from pg_catalog.pg_attribute a "
    "      where a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped), "
    "pg_catalog.has_table_privilege(c.oid, 'SELECT'), pg_catalog.has_table_privilege(c.oid, 'DELETE') "
    "from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid = c.relnamespace "
    "where n.nspname = any(%s) and c.relkind in ('r', 'p', 'v', 'm')"
)
Q_SCHEMAS = (
    "select nspname, pg_catalog.has_schema_privilege(oid, 'USAGE') "
    "from pg_catalog.pg_namespace where nspname = any(%s)"
)
Q_ROLES = "select rolname from pg_catalog.pg_roles where rolname = any(%s)"
Q_SETTINGS = (
    "select pg_catalog.current_setting('cron.timezone', true), "
    "pg_catalog.current_setting('cron.database_name', true), pg_catalog.current_database()"
)
Q_JOBS = "select jobname, schedule, command, active from cron.job where jobname = any(%s)"
Q_VAULT = (
    "select name, id::text, pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(decrypted_secret, 'UTF8')), "
    "'hex') from vault.decrypted_secrets where name = any(%s)"
)
Q_NOW = "select pg_catalog.now()"
Q_RUNS = (
    "select d.start_time, d.status from cron.job_run_details d join cron.job j on j.jobid = d.jobid "
    "where j.jobname = %s order by d.start_time desc nulls last limit 10"
)
Q_RESPONSES = "select created, status_code, timed_out from net._http_response order by created desc limit 10"

ALL_EXTENSIONS = (*EXTENSION_SCHEMA, VAULT_EXTENSION)


class Db(Protocol):
    def rows(self, sql: str, params: Any = None) -> list[tuple]: ...

    def run(self, sql: str, params: Any = None) -> None: ...

    def transaction(self) -> contextlib.AbstractContextManager[Any]: ...


class PgDb:
    """The thin layer over a psycopg connection (autocommit; `transaction()` for one block)."""

    def __init__(self, conn) -> None:
        self.conn = conn

    def rows(self, sql: str, params: Any = None) -> list[tuple]:
        return self.conn.execute(sql, params).fetchall()

    def run(self, sql: str, params: Any = None) -> None:
        self.conn.execute(sql, params or None)

    def transaction(self) -> contextlib.AbstractContextManager[Any]:
        return self.conn.transaction()


def read_catalog(db: Db) -> Catalog:
    cat = Catalog()
    names = list(ALL_EXTENSIONS)
    cat.available = {str(n): str(v) for n, v in db.rows(Q_AVAILABLE, [names])}
    cat.installed = {str(n): str(v) for n, v in db.rows(Q_INSTALLED, [names])}
    schemas = list(verify.EXTENSION_SCHEMAS)
    for name, types, argnames, ndefaults, executable in db.rows(Q_FUNCTIONS, [schemas]):
        cat.functions.setdefault(str(name), []).append(Function(
            tuple(str(types).split(",")) if types else (), tuple(str(argnames).split(",")) if argnames else (),
            int(ndefaults or 0), bool(executable)))
    for name, columns, can_select, can_delete in db.rows(Q_RELATIONS, [schemas]):
        cat.relations[str(name)] = Relation(frozenset(str(c) for c in columns or ()), bool(can_select),
                                            bool(can_delete))
    cat.schema_usage = {str(n): bool(u) for n, u in db.rows(Q_SCHEMAS, [schemas])}
    cat.roles = {str(r[0]) for r in db.rows(Q_ROLES, [list(verify.API_ROLES)])}
    tz, cron_db, database = db.rows(Q_SETTINGS)[0]
    cat.timezone, cat.cron_database, cat.database = tz, cron_db, str(database)
    return cat


@dataclass(frozen=True)
class FunctionNeed:
    """The leading argument types a call needs (later arguments must have defaults); for a call
    with named arguments, the names that must match, and the position of the first argument the
    call leaves out (it and every later one must have a default)."""

    argtypes: tuple[str, ...]
    argnames: tuple[str, ...] = ()
    skipped_from: int | None = None


FUNCTIONS: dict[str, FunctionNeed] = {
    "cron.schedule": FunctionNeed(("text", "text", "text")),
    "cron.unschedule": FunctionNeed(("text",)),
    "net.http_post": FunctionNeed(("text", "jsonb", "jsonb", "jsonb", "integer"),
                                  ("url", "body", "params", "headers", "timeout_milliseconds"), skipped_from=2),
    "vault.create_secret": FunctionNeed(("text", "text", "text")),
    "vault.update_secret": FunctionNeed(("uuid", "text", "text", "text")),
}
# relation -> (columns used, needs select, needs delete)
RELATIONS: dict[str, tuple[frozenset[str], bool, bool]] = {
    "cron.job": (frozenset({"jobid", "jobname", "schedule", "command", "active"}), True, False),
    # the cleanup job deletes from it as the user who scheduled it
    "cron.job_run_details": (frozenset({"jobid", "status", "start_time", "end_time"}), True, True),
    "net._http_response": (frozenset({"created", "status_code", "timed_out"}), True, False),
    "vault.decrypted_secrets": (frozenset({"id", "name", "decrypted_secret"}), True, False),
    "vault.secrets": (frozenset({"id", "name"}), False, True),
}
NEEDS = {
    "set": (("cron.schedule", "net.http_post", "vault.create_secret", "vault.update_secret"),
            ("cron.job", "cron.job_run_details", "vault.decrypted_secrets")),
    "show": ((), ("cron.job", "cron.job_run_details", "net._http_response")),
    "remove-cron": (("cron.unschedule",), ("cron.job",)),
    "remove-vault": ((), ("vault.decrypted_secrets", "vault.secrets")),
    "show-vault": ((), ("vault.decrypted_secrets",)),
}


def function_ok(found: list[Function], need: FunctionNeed) -> bool:
    k = len(need.argtypes)
    for f in found:
        if f.argtypes[:k] != need.argtypes or len(f.argtypes) - k > f.ndefaults:
            continue
        if need.argnames and f.argnames[:len(need.argnames)] != need.argnames:
            continue
        if need.skipped_from is not None and len(f.argtypes) - f.ndefaults > need.skipped_from:
            continue
        if f.executable:
            return True
    return False


def catalog_problems(cat: Catalog, need: str) -> list[str]:
    """What the catalog lacks for `need` (a key of NEEDS); empty when everything is there."""
    functions, relations = NEEDS[need]
    out: list[str] = []
    for name in functions:
        spec = FUNCTIONS[name]
        if not function_ok(cat.functions.get(name, []), spec):
            args = ", ".join(f"{a} {t}" if a else t for a, t in
                             zip(spec.argnames or ("",) * len(spec.argtypes), spec.argtypes, strict=True))
            out.append(f"function {name}({args}) is missing, has another signature or is not executable by this role")
    for name in relations:
        columns, select, delete = RELATIONS[name]
        rel = cat.relations.get(name)
        if rel is None:
            out.append(f"{name} is missing")
            continue
        if not columns <= rel.columns:
            out.append(f"{name} lacks the column(s) {', '.join(sorted(columns - rel.columns))}")
        if (select and not rel.can_select) or (delete and not rel.can_delete):
            out.append(f"this role may not {'select from' if select and not rel.can_select else 'delete from'} {name}")
    for name in {n.split(".", 1)[0] for n in (*functions, *relations)}:
        if not cat.schema_usage.get(name, False):
            out.append(f"this role has no usage on schema {name}")
    return out


def refuse(problems: list[str]) -> None:
    if problems:
        raise ToolError("REFUSED: " + "; ".join(problems))


def availability_problems(cat: Catalog) -> list[str]:
    out = [f"{name} is not available on this server (pg_available_extensions)"
           for name in EXTENSION_SCHEMA if name not in cat.available and name not in cat.installed]
    if VAULT_EXTENSION not in cat.installed:
        out.append(f"{VAULT_EXTENSION} is not installed (the URL and the token are kept in the vault)")
    missing_roles = sorted(set(verify.API_ROLES) - cat.roles)
    if missing_roles:
        out.append("the API roles are missing: " + ", ".join(missing_roles))
    return out


def schedule_problems(cat: Catalog) -> list[str]:
    out: list[str] = []
    if cat.timezone not in UTC_ZONES:
        shown = "not set" if cat.timezone is None else sql_text(str(cat.timezone)[:40])
        out.append(f"cron.timezone is {shown}, not UTC or GMT: the jobs would fire at other moments")
    if (cat.cron_database or "postgres") != cat.database:
        out.append("cron.database_name is not this database: pg_cron would not run jobs scheduled here")
    return out


# --- state, apply ---------------------------------------------------------------------------


def read_jobs(db: Db) -> dict[str, Job]:
    return {str(n): Job(str(s), str(c), bool(a)) for n, s, c, a in db.rows(Q_JOBS, [[MONITOR_JOB, CLEANUP_JOB]])}


def read_vault(db: Db) -> dict[str, VaultEntry]:
    return {str(n): VaultEntry(str(i), None if d is None else str(d))
            for n, i, d in db.rows(Q_VAULT, [[URL_SECRET, TOKEN_SECRET]])}


RECORDED_AT = "docs/runbooks/alerts.md, \"The monitor's schedule\""


def platform_defaults_line(n: int) -> str:
    return (f"pg_net platform defaults: {n} object(s) of schema net stay reachable by anon and authenticated "
            f"(granted by the platform's own role, not revocable here; recorded in {RECORDED_AT}; verify.py "
            "accepts them only while the API refuses schema net)")


def _quiet(_line: str) -> None:
    return None


def execute(db: Db, steps: list[Step], out: Callable[[str], None]) -> None:
    for s in steps:
        db.run(s.sql, list(s.params) if s.params else None)
        out(s.what)


@dataclass
class SetResult:
    changed: int = 0
    not_revoked: list[str] = field(default_factory=list)  # still reachable, not a platform default
    platform_defaults: int = 0  # objects of pg_net's platform defaults still reachable (accepted)
    paused: list[str] = field(default_factory=list)


def apply_set(db: Db, url: str, token: str, out: Callable[[str], None] = print) -> SetResult:
    """Everything `set` does, in one transaction: refusals raise ToolError and nothing stays."""
    result = SetResult()
    with db.transaction():
        cat = read_catalog(db)
        refuse(availability_problems(cat))
        steps = extension_steps(cat.installed)
        execute(db, steps, out)
        result.changed += len(steps)
        if steps:
            cat = read_catalog(db)
        refuse(catalog_problems(cat, "set") + schedule_problems(cat))

        jobs, entries = read_jobs(db), read_vault(db)
        steps = vault_steps(entries, url, token)
        execute(db, steps, out)
        result.changed += len(steps)

        # Every revoke is attempted; only those that closed something are reported and counted as
        # changes (a revoke of another role's grant succeeds and changes nothing).
        reach = verify.extension_reach(db.rows)
        steps = revoke_steps(reach)
        execute(db, steps, _quiet)
        still = verify.extension_reach(db.rows) if steps else reach
        left = {(r.kind, r.name) for r in still}
        keys = list(dict.fromkeys((r.kind, r.name) for r in reach))  # one step each, in this order
        closed = [s for key, s in zip(keys, steps, strict=True) if key not in left]
        for s in closed:
            out(s.what)
        result.changed += len(closed)
        open_, defaults = verify.split_reach(still)
        result.not_revoked = [r.label() for r in open_]
        result.platform_defaults = len({(r.kind, r.name) for r in defaults})
        if steps:
            # the revokes must not have taken anything this role (and so the jobs) needs
            refuse(catalog_problems(read_catalog(db), "set"))

        steps = job_steps(jobs)
        execute(db, steps, out)
        result.changed += len(steps)
        result.paused = sorted(name for name, job in jobs.items() if not job.active)
    return result


def apply_remove(db: Db, out: Callable[[str], None] = print) -> int:
    with db.transaction():
        cat = read_catalog(db)
        jobs: dict[str, Job] = {}
        if "pg_cron" in cat.installed:
            refuse(catalog_problems(cat, "remove-cron"))
            jobs = read_jobs(db)
        entries: dict[str, VaultEntry] = {}
        if VAULT_EXTENSION in cat.installed:
            refuse(catalog_problems(cat, "remove-vault"))
            entries = read_vault(db)
        steps = remove_steps(jobs, entries)
        execute(db, steps, out)
    return len(steps)


# --- show -----------------------------------------------------------------------------------


def _field_values(text: str, low: int, high: int) -> set[int]:
    if text == "*":
        return set(range(low, high + 1))
    values: set[int] = set()
    for part in text.split(","):
        a, _, b = part.partition("-")
        if not a.isdigit() or (b and not b.isdigit()):
            raise ToolError(f"unsupported cron field: {text}")
        lo, hi = int(a), int(b) if b else int(a)
        if not low <= lo <= hi <= high:
            raise ToolError(f"cron field out of range: {text}")
        values |= set(range(lo, hi + 1))
    return values


def fires(expr: str, at: datetime) -> bool:
    """Does a five-field expression (lists and ranges in minute and hour, `*` elsewhere) fire at
    this UTC minute?"""
    fields = expr.split()
    if len(fields) != 5 or any(f != "*" for f in fields[2:]):
        raise ToolError(f"unsupported cron expression: {expr}")
    return at.minute in _field_values(fields[0], 0, 59) and at.hour in _field_values(fields[1], 0, 23)


def last_moment(expr: str, now: datetime, grace: timedelta = SHOW_GRACE) -> datetime | None:
    """The last minute the expression fired at least `grace` before `now` (within two days)."""
    t = (now - grace).astimezone(UTC).replace(second=0, microsecond=0)
    for _ in range(2 * 24 * 60):
        if fires(expr, t):
            return t
        t -= timedelta(minutes=1)
    return None


def _utc(t: datetime | None) -> str:
    return "?" if t is None else t.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def moment_verdict(moment: datetime | None, runs: list[tuple], responses: list[tuple], now: datetime) -> str:
    """One plain line: was the last scheduled moment called, and did the Worker answer 200?"""
    if moment is None:
        return "last scheduled moment: none in the last two days"
    head = f"last scheduled moment {moment.strftime('%Y-%m-%d %H:%M')} UTC:"

    def near(t: datetime | None) -> bool:
        return t is not None and moment <= t < moment + MOMENT_SLACK

    run = next((r for r in runs if near(r[0])), None)
    if run is None:
        return f"{head} NOT called (no run of {MONITOR_JOB} was recorded then)"
    if str(run[1]) != "succeeded":
        return f"{head} the job ran but did not succeed (status {run[1]}): the call was not sent"
    answer = next((r for r in responses if near(r[0])), None)
    if answer is None:
        if now - moment > timedelta(hours=6):
            return f"{head} called; its HTTP result is no longer kept (pg_net keeps them for 6 hours by default)"
        return f"{head} called, but pg_net kept no HTTP result for it (not answered yet, or dropped)"
    if answer[2]:
        return f"{head} called, and the call TIMED OUT"
    if answer[1] == 200:
        return f"{head} called and answered 200"
    return f"{head} called, but answered {answer[1]} (401: the tokens differ or RUN_TOKEN is not set)"


def reach_line(reach: Iterable[verify.Reach]) -> str:
    """One line for `show`: what of the three extensions the API roles can still reach."""
    open_, defaults = verify.split_reach(reach)
    n = len({(r.kind, r.name) for r in defaults})
    head = (f"API roles: {n} pg_net platform default object(s) open (not revocable, recorded in {RECORDED_AT})"
            if n else "API roles: no pg_net platform default open")
    if not open_:
        return head + ("; nothing else reachable" if n else "; nothing of pg_cron, pg_net or the vault reachable")
    names = [r.label() for r in open_]
    return (f"{head}; NOT CLOSED, {len(names)} more reachable (run set; verify.py fails): " + ", ".join(names[:20])
            + (f" (and {len(names) - 20} more)" if len(names) > 20 else ""))


def show(db: Db, env: Mapping[str, str], out: Callable[[str], None] = print) -> int:
    cat = read_catalog(db)
    for name in ALL_EXTENSIONS:
        if name in cat.installed:
            out(f"extension {name}: {cat.installed[name]} (installed)")
        elif name in cat.available:
            out(f"extension {name}: {cat.available[name]} available, not installed")
        else:
            out(f"extension {name}: not available")
    if "pg_cron" not in cat.installed:
        out("nothing is scheduled: pg_cron is not installed (run set)")
        return 1
    out(f"cron.timezone: {cat.timezone or 'not set'}")
    problems = catalog_problems(cat, "show")
    if problems:
        out("cannot read the schedule: " + "; ".join(problems))
        return 1
    out(reach_line(verify.extension_reach(db.rows)))
    jobs = read_jobs(db)
    desired = desired_jobs()
    for name in (MONITOR_JOB, CLEANUP_JOB):
        job = jobs.get(name)
        if job is None:
            out(f"job {name}: not scheduled")
        else:
            same = (job.schedule, job.command) == desired[name]
            out(f"job {name}: {job.schedule} (UTC), {'active' if job.active else 'PAUSED'}, "
                f"{'as this tool sets it' if same else 'DIFFERS from what this tool sets (run set)'}")
    if VAULT_EXTENSION in cat.installed and not catalog_problems(cat, "show-vault"):
        entries = read_vault(db)
        for name, key in ((URL_SECRET, "MONITOR_URL"), (TOKEN_SECRET, "MONITOR_RUN_TOKEN")):
            have = entries.get(name)
            if have is None:
                out(f"vault {name}: missing")
                continue
            mine = env.get(key, "").strip()
            match = "not compared (not in the env file)" if not mine else (
                "the same as the env file" if have.digest == digest(mine) else "DIFFERENT from the env file")
            out(f"vault {name}: present (not shown), {match}")
    runs = db.rows(Q_RUNS, [MONITOR_JOB])
    out(f"last {len(runs)} run(s) of {MONITOR_JOB}:")
    for start, status in runs:
        out(f"  {_utc(start)}  {status}")
    responses = db.rows(Q_RESPONSES)
    out(f"last {len(responses)} HTTP result(s) kept by pg_net:")
    for created, code, timed_out in responses:
        out(f"  {_utc(created)}  {code if code is not None else '-'}  timed out: {'yes' if timed_out else 'no'}")
    now = db.rows(Q_NOW)[0][0]
    out(moment_verdict(last_moment(MONITOR_SCHEDULE, now), runs, responses, now))
    return 0


# --- the command line -----------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="monitor_schedule.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--env-file", required=True)
    p.add_argument("--local", action="store_true", help="allow only a local database (tests)")
    p.add_argument("--dry-run", action="store_true", help="set, remove: print the statements, connect to nothing")
    p.add_argument("--rotate-token", action="store_true", help="set: generate a new MONITOR_RUN_TOKEN")
    p.add_argument("command", choices=("set", "show", "remove"))
    return p


def guard(env: Mapping[str, str], local: bool) -> None:
    """The project-ref (or local-host) guard, without connecting."""
    deploylib.require(env, "SUPABASE_DB_URL")
    db = deploylib.parse_db_url(env["SUPABASE_DB_URL"])
    if local:
        deploylib.check_local(db)
    else:
        deploylib.require(env, "SUPABASE_PROJECT_REF")
        deploylib.check_project_ref(db, env["SUPABASE_PROJECT_REF"])


def main(argv: list[str] | None = None, *, connect=deploylib.connect_from_env) -> int:
    args = build_parser().parse_args(argv)
    hidden: list[str] = []
    try:
        if args.dry_run and args.command == "show":
            raise ToolError("--dry-run goes with set or remove")
        if args.rotate_token and args.command != "set":
            raise ToolError("--rotate-token goes with set")
        env = deploylib.load_env(args.env_file)
        hidden = deploylib.secret_values(env)
        guard(env, args.local)

        if args.command == "set":
            deploylib.require(env, "MONITOR_URL")
            url = monitor_url(env["MONITOR_URL"])
            token = env.get("MONITOR_RUN_TOKEN", "").strip()
            generated = args.rotate_token or not token
            token = new_token() if generated else check_token(token)
            hidden.append(token)
            if args.dry_run:
                print_steps("set --dry-run: the statements `set` runs, in order, in one transaction "
                            "(every secret replaced; nothing was connected to):", dry_run_set(), hidden)
                print("a new MONITOR_RUN_TOKEN would be generated and saved to the env file"
                      if generated else "MONITOR_RUN_TOKEN from the env file (not shown)")
                return 0
            conn = connect(env, local=args.local, autocommit=True)
            try:
                if generated:
                    # saved before it is used, so a failure below never loses the token in use
                    deploylib.set_env_values(args.env_file, {"MONITOR_RUN_TOKEN": token})
                result = apply_set(PgDb(conn), url, token)
            finally:
                conn.close()
            print("nothing to change" if not result.changed else f"{result.changed} change(s), committed")
            if generated:
                print("MONITOR_RUN_TOKEN generated and saved to the env file (not shown); put the same value in "
                      "the Worker's secret RUN_TOKEN (docs/runbooks/first-deployment.md, Part 6)")
            for name in result.paused:
                print(f"note: {name} is paused (active = false); set leaves it paused")
            if result.platform_defaults:
                print(platform_defaults_line(result.platform_defaults))
            if result.not_revoked:
                print("NOT CLOSED: these stay reachable by an API role and are no pg_net platform default "
                      "(this role could not revoke them): " + ", ".join(result.not_revoked))
                print("verify.py fails until they are closed (docs/runbooks/alerts.md, \"The monitor's schedule\")")
                return 2
            return 0

        if args.command == "remove":
            if args.dry_run:
                print_steps("remove --dry-run: the statements `remove` runs, in order, in one transaction "
                            "(nothing was connected to):", remove_steps((MONITOR_JOB, CLEANUP_JOB),
                                                                         (URL_SECRET, TOKEN_SECRET)), hidden)
                return 0
            conn = connect(env, local=args.local, autocommit=True)
            try:
                n = apply_remove(PgDb(conn))
            finally:
                conn.close()
            print("nothing to remove" if not n else f"{n} removal(s), committed; the extensions are left installed")
            return 0

        conn = connect(env, local=args.local, autocommit=True)
        try:
            conn.execute("set default_transaction_read_only = on")
            return show(PgDb(conn), env)
        finally:
            conn.close()
    except ToolError as e:
        return deploylib.fail(deploylib.mask(str(e), hidden))
    except Exception as e:
        return deploylib.fail("failed: " + deploylib.describe_error(e, hidden))


if __name__ == "__main__":
    sys.exit(main())
