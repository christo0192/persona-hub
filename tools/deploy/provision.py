"""Provision a migrated database: the allowed sign-in domain, the admin emails and the worker
role's password.

usage:
  python tools/deploy/provision.py --env-file <path> [--worker-env <path>] [--rotate-worker-password]

Env file keys:
  SUPABASE_DB_URL, SUPABASE_PROJECT_REF   migration-role connection string and its project ref
  ALLOWED_DOMAIN                          the company's email domain (every sign-in is refused until set)
  ADMIN_EMAILS                            comma-separated admin emails, all in ALLOWED_DOMAIN
  REQUIRE_HD_CLAIM                        optional, true or false
  HUB_WORKER_DB_PASSWORD                  optional; generated when empty and written back here
  SUPABASE_POOLER_HOST                    optional, e.g. aws-0-<region>.pooler.supabase.com; with
                                          --worker-env the worker's two connection strings are written

The worker password is generated locally (32 random bytes, URL-safe) and never printed. It is
sent to the server already hashed (SCRAM-SHA-256, computed by libpq on this machine), so the
plain password does not appear in any server log. With --worker-env, the file named there gets
HUB_DATABASE_URL (pooler, transaction mode, port 6543), HUB_DATABASE_SESSION_URL (pooler,
session mode, port 5432, for the single-instance lock) and a generated HUB_LOG_SALT when the
file has none; give it to the worker host with `fly secrets import` (docs/runbooks).
"""

from __future__ import annotations

import argparse
import re
import secrets
import sys
from pathlib import Path

import deploylib
from deploylib import ToolError

DOMAIN_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.[a-z]{2,63}")
EMAIL_LOCAL_RE = re.compile(r"[a-z0-9._%+-]{1,64}")
POOLER_RE = re.compile(r"[a-z0-9.-]+\.pooler\.supabase\.com")


def parse_admins(domain: str, raw: str) -> list[str]:
    """Lower-cased admin emails; each must be a plain address in `domain`."""
    admins = [a.strip().lower() for a in raw.split(",") if a.strip()]
    if not admins:
        raise ToolError("ADMIN_EMAILS must name at least one admin")
    for a in admins:
        local, at, dom = a.partition("@")
        if not at or dom != domain or not EMAIL_LOCAL_RE.fullmatch(local):
            raise ToolError("an admin email is not a plain address in ALLOWED_DOMAIN")
    return sorted(set(admins))


def parse_domain(raw: str) -> str:
    domain = raw.strip().lower()
    if not DOMAIN_RE.fullmatch(domain):
        raise ToolError("ALLOWED_DOMAIN does not look like an email domain (example.com)")
    return domain


def parse_bool(raw: str | None, name: str) -> bool | None:
    if raw is None or raw.strip() == "":
        return None
    low = raw.strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise ToolError(f"{name} must be true or false")


def new_password() -> str:
    return secrets.token_urlsafe(32)


def worker_urls(ref: str, password: str, pooler_host: str) -> dict[str, str]:
    """The worker's two connection strings through the pooler (IPv4 reachable)."""
    if not POOLER_RE.fullmatch(pooler_host):
        raise ToolError("SUPABASE_POOLER_HOST must be the pooler host name (<something>.pooler.supabase.com)")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", password):
        raise ToolError("the worker password must be URL-safe (letters, digits, - and _)")
    user = f"hub_worker.{ref}"
    return {
        "HUB_DATABASE_URL": f"postgresql://{user}:{password}@{pooler_host}:6543/postgres?sslmode=require",
        "HUB_DATABASE_SESSION_URL": f"postgresql://{user}:{password}@{pooler_host}:5432/postgres?sslmode=require",
    }


def apply(conn, *, domain: str, admins: list[str], require_hd: bool | None, worker_password: str) -> None:
    """One transaction: the domain flag, the admin rows, the optional hd flag and the worker
    password (sent as a SCRAM verifier)."""
    from psycopg import sql
    from psycopg.types.json import Jsonb

    verifier = conn.pgconn.encrypt_password(worker_password.encode(), b"hub_worker", b"scram-sha-256").decode()
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            "select to_regclass('private.app_flag') is not null, to_regclass('private.admin_email') is not null"
        )
        if not all(cur.fetchone()):
            raise ToolError("the database is not migrated yet (private.app_flag is missing): run migrate.py up first")
        cur.execute(
            "insert into private.app_flag (name, value, updated_at) values ('allowed_email_domain', %s, now()) "
            "on conflict (name) do update set value = excluded.value, updated_at = now()",
            [Jsonb(domain)],
        )
        if require_hd is not None:
            cur.execute(
                "insert into private.app_flag (name, value, updated_at) values ('require_hd_claim', %s, now()) "
                "on conflict (name) do update set value = excluded.value, updated_at = now()",
                [Jsonb(require_hd)],
            )
        for a in admins:
            cur.execute(
                "insert into private.admin_email (email, note) values (%s, 'set at provisioning') "
                "on conflict (email) do nothing",
                [a],
            )
        cur.execute(sql.SQL("alter role hub_worker password {}").format(sql.Literal(verifier)))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="provision.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--env-file", required=True)
    p.add_argument("--local", action="store_true", help="allow only a local database (tests)")
    p.add_argument("--worker-env", type=Path, help="write the worker's connection strings and log salt here")
    p.add_argument("--rotate-worker-password", action="store_true", help="generate a new worker password")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    hidden: list[str] = []
    try:
        env = deploylib.load_env(args.env_file)
        hidden = deploylib.secret_values(env)
        deploylib.require(env, "ALLOWED_DOMAIN", "ADMIN_EMAILS")
        domain = parse_domain(env["ALLOWED_DOMAIN"])
        admins = parse_admins(domain, env["ADMIN_EMAILS"])
        require_hd = parse_bool(env.get("REQUIRE_HD_CLAIM"), "REQUIRE_HD_CLAIM")
        password = env.get("HUB_WORKER_DB_PASSWORD", "")
        generated = args.rotate_worker_password or not password
        if generated:
            password = new_password()
        hidden.append(password)
        urls: dict[str, str] = {}
        if args.worker_env:
            deploylib.require(env, "SUPABASE_POOLER_HOST", "SUPABASE_PROJECT_REF")
            urls = worker_urls(env["SUPABASE_PROJECT_REF"], password, env["SUPABASE_POOLER_HOST"].strip().lower())
        conn = deploylib.connect_from_env(env, local=args.local, autocommit=True)
        try:
            if generated:
                # saved before it is set, so a failure below never loses the password in use
                deploylib.set_env_values(args.env_file, {"HUB_WORKER_DB_PASSWORD": password})
            apply(conn, domain=domain, admins=admins, require_hd=require_hd, worker_password=password)
        finally:
            conn.close()
        print("worker password " + ("generated, saved to the env file and " if generated else "from the env file ")
              + "set on the role (not shown)")
        if args.worker_env:
            existing = deploylib.load_env(args.worker_env) if args.worker_env.exists() else {}
            if not existing.get("HUB_LOG_SALT"):
                urls["HUB_LOG_SALT"] = secrets.token_urlsafe(32)
            deploylib.set_env_values(args.worker_env, urls)
            print(f"worker connection strings written to {args.worker_env} (not shown)")
        print(f"allowed domain set; admin emails: {len(admins)}"
              + ("" if require_hd is None else f"; require_hd_claim: {str(require_hd).lower()}"))
    except ToolError as e:
        return deploylib.fail(deploylib.mask(str(e), hidden))
    except Exception as e:
        return deploylib.fail("failed: " + deploylib.describe_error(e, hidden))
    return 0


if __name__ == "__main__":
    sys.exit(main())
