"""Dump the hosted database before a production migration (design 9: dump first).

usage:
  python tools/deploy/dump.py --env-file <path> --out-dir <folder> [--pg-dump <path>] [--full]

Writes two files named after the time (UTC) into --out-dir:
  <time>-schema.sql       the app's schemas (api, app, private, worker) and the migration
                          history, schema only (plain SQL)
  <time>-app-tables.dump  the data of the tables that cannot be rebuilt from the sources
                          (allow lists, admin and user rows, promise marks, program facts,
                          playbook snippets, erasure suppressions, flags, the work calendar,
                          the access log), custom format for pg_restore
With --full, also <time>-full.dump: every row of the app's schemas. That file holds lead data:
keep it only in a private, encrypted folder and delete it after the change is confirmed.

Needs pg_dump 17 (PostgreSQL client tools) on PATH or given with --pg-dump. The password goes to
pg_dump through its environment (PGPASSWORD), never on the command line, and is never printed.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import deploylib
from deploylib import DbUrl, ToolError

APP_SCHEMAS = ("api", "app", "private", "worker")
APP_OWNED_TABLES = (
    "private.admin_email",
    "private.app_flag",
    "private.app_user",
    "private.leadership_allowlist",
    "private.owner_alias",
    "private.promise_mark",
    "private.erasure_suppression",
    "private.work_calendar",
    "private.access_log",
    "app.program_fact",
    "app.playbook_snippet",
    "app.persona",
    "app.taxonomy_label",
    "supabase_migrations.schema_migrations",
)


def connection_args(db: DbUrl) -> list[str]:
    return ["--host", db.host, "--port", str(db.port), "--username", db.user, "--dbname", db.dbname]


def child_env(db: DbUrl, base: dict[str, str] | None = None) -> dict[str, str]:
    """pg_dump's environment: the caller's, without other PG* settings, plus the password."""
    env = {k: v for k, v in (os.environ if base is None else base).items() if not k.upper().startswith("PG")}
    env["PGSSLMODE"] = db.sslmode
    env["PGCONNECT_TIMEOUT"] = "20"
    if db.password:
        env["PGPASSWORD"] = db.password
    return env


def commands(pg_dump: str, db: DbUrl, out_dir: Path, stamp: str, *, full: bool) -> list[tuple[str, list[str]]]:
    conn = connection_args(db)
    schemas = [a for s in (*APP_SCHEMAS, "supabase_migrations") for a in ("--schema", s)]
    out = [
        ("schema", [pg_dump, *conn, "--schema-only", "--no-privileges", *schemas,
                    "--file", str(out_dir / f"{stamp}-schema.sql")]),
        ("app tables", [pg_dump, *conn, "--data-only", "--format=custom",
                        *[a for t in APP_OWNED_TABLES for a in ("--table", t)],
                        "--file", str(out_dir / f"{stamp}-app-tables.dump")]),
    ]
    if full:
        out.append(("full", [pg_dump, *conn, "--format=custom", *[a for s in APP_SCHEMAS for a in ("--schema", s)],
                             "--file", str(out_dir / f"{stamp}-full.dump")]))
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="dump.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--env-file", required=True)
    p.add_argument("--out-dir", required=True, type=Path)
    p.add_argument("--pg-dump", default="pg_dump", help="path of pg_dump 17")
    p.add_argument("--full", action="store_true", help="also every row of the app's schemas (lead data)")
    p.add_argument("--local", action="store_true", help="allow only a local database (tests)")
    args = p.parse_args(argv)
    hidden: list[str] = []
    try:
        env = deploylib.load_env(args.env_file)
        hidden = deploylib.secret_values(env)
        deploylib.require(env, "SUPABASE_DB_URL")
        db = deploylib.parse_db_url(env["SUPABASE_DB_URL"])
        if args.local:
            deploylib.check_local(db)
        else:
            deploylib.require(env, "SUPABASE_PROJECT_REF")
            deploylib.check_project_ref(db, env["SUPABASE_PROJECT_REF"])
        exe = shutil.which(args.pg_dump)
        if not exe:
            raise ToolError("pg_dump was not found: install the PostgreSQL 17 client tools or pass --pg-dump <path>")
        args.out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        for name, cmd in commands(exe, db, args.out_dir, stamp, full=args.full):
            r = subprocess.run(cmd, env=child_env(db), capture_output=True, text=True, check=False)
            if r.returncode != 0:
                first = (r.stderr or "").strip().splitlines()[:2]
                raise ToolError(f"pg_dump ({name}) failed: " + deploylib.mask(" | ".join(first), hidden))
            print(f"dumped {name}: {Path(cmd[-1]).name}")
        print(f"files in {args.out_dir}" + (" (the full dump holds lead data: keep it private)" if args.full else ""))
    except ToolError as e:
        return deploylib.fail(deploylib.mask(str(e), hidden))
    except Exception as e:
        return deploylib.fail("failed: " + deploylib.describe_error(e, hidden))
    return 0


if __name__ == "__main__":
    sys.exit(main())
