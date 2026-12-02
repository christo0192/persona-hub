"""Apply the repository's migrations to a database, with a history table the Supabase CLI
also reads (`supabase_migrations.schema_migrations`: version, statements, name).

usage:
  python tools/deploy/migrate.py --env-file <path> status
  python tools/deploy/migrate.py --env-file <path> up [--dry-run] [--maintenance]
  python tools/deploy/migrate.py --env-file <path> down --confirm <version>

Env file keys: SUPABASE_DB_URL (a connection string with the migration role, the project's
`postgres` user), SUPABASE_PROJECT_REF. The connection string must name that project ref;
with `--local` it must point at 127.0.0.1 or localhost instead (tests and CI rehearsals).

- `up` applies every pending file of supabase/migrations/ in version order, all in ONE
  transaction, recording each in the history table; a failure rolls everything back.
  `--dry-run` lists the pending files and changes nothing. `--maintenance` turns the app's
  maintenance flag on (its own short transaction) before applying and off after; on a failure
  it is left on, so the app keeps writes paused until someone looks.
- `down` applies the down file (supabase/migrations_down/, same file name) of the NEWEST
  applied migration and removes its history row, in one transaction. `--confirm` must repeat
  that migration's version.
- It refuses to run when the history names a version that has no file here (the database is
  ahead of this checkout), when a pending file is older than the newest applied one, or when
  the app's schemas exist without any history (look first).

Nothing secret is printed; errors show their type and a masked first line.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import deploylib
from deploylib import ToolError

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DIR = ROOT / "supabase"
NAME_RE = re.compile(r"(\d{14})_([a-z0-9_]+)\.sql")
APP_SCHEMAS = ("api", "app", "private", "worker")
HISTORY = "supabase_migrations.schema_migrations"


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    path: Path


def read_migrations(directory: Path) -> list[Migration]:
    """Migration files in version order. Raises ToolError on a badly named file or a repeated
    version."""
    out: list[Migration] = []
    seen: set[str] = set()
    for path in sorted(directory.glob("*.sql")):
        m = NAME_RE.fullmatch(path.name)
        if not m:
            raise ToolError(f"badly named migration file: {path.name} (want YYYYMMDDHHMMSS_name.sql)")
        if m.group(1) in seen:
            raise ToolError(f"two migration files share version {m.group(1)}")
        seen.add(m.group(1))
        out.append(Migration(m.group(1), m.group(2), path))
    return sorted(out, key=lambda x: x.version)


def pending(files: list[Migration], applied: set[str]) -> list[Migration]:
    """Files still to apply. Refuses a history version with no file, and a pending file older
    than the newest applied one (an out-of-order migration would run against a schema it was
    not written for)."""
    known = {f.version for f in files}
    unknown = sorted(applied - known)
    if unknown:
        raise ToolError(
            "REFUSED: the database has applied migrations this checkout does not have: "
            + ", ".join(unknown) + " (update the checkout first)"
        )
    todo = [f for f in files if f.version not in applied]
    if applied and todo and todo[0].version < max(applied):
        raise ToolError(
            f"REFUSED: {todo[0].path.name} is older than the newest applied migration {max(applied)}"
        )
    return todo


def ensure_history(cur) -> None:
    cur.execute("create schema if not exists supabase_migrations")
    cur.execute(f"create table if not exists {HISTORY} (version text not null primary key)")
    cur.execute(f"alter table {HISTORY} add column if not exists statements text[]")
    cur.execute(f"alter table {HISTORY} add column if not exists name text")


def applied_versions(cur) -> set[str]:
    cur.execute("select to_regclass(%s) is not null", [HISTORY])
    if not cur.fetchone()[0]:
        return set()
    cur.execute(f"select version from {HISTORY}")
    return {r[0] for r in cur.fetchall()}


def app_schemas_present(cur) -> list[str]:
    cur.execute("select nspname from pg_namespace where nspname = any(%s) order by 1", [list(APP_SCHEMAS)])
    return [r[0] for r in cur.fetchall()]


def _set_role(cur, role: str | None) -> None:
    if role:
        from psycopg import sql

        cur.execute(sql.SQL("set local role {}").format(sql.Identifier(role)))


def set_maintenance(conn, on: bool) -> bool:
    """Set the app's maintenance flag in its own transaction. False when the flag table does
    not exist yet (a first deployment)."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("select to_regclass('private.app_flag') is not null")
        if not cur.fetchone()[0]:
            return False
        cur.execute(
            "insert into private.app_flag (name, value, updated_at) values ('maintenance', %s::jsonb, now()) "
            "on conflict (name) do update set value = excluded.value, updated_at = now()",
            ["true" if on else "false"],
        )
    return True


def migrate_up(conn, files: list[Migration], *, role: str | None = None, dry_run: bool = False,
               maintenance: bool = False, out=print) -> list[Migration]:
    """Apply the pending files in one transaction. Returns what was (or would be) applied."""
    with conn.cursor() as cur:
        applied = applied_versions(cur)
        if not applied and app_schemas_present(cur):
            raise ToolError(
                "REFUSED: the app's schemas exist but there is no migration history; look first "
                "(supabase_migrations.schema_migrations is missing or empty)"
            )
    conn.rollback()
    todo = pending(files, applied)
    if dry_run or not todo:
        for f in todo:
            out(f"pending: {f.path.name}")
        out(f"{len(todo)} pending, {len(applied)} applied" + (" (dry run, nothing changed)" if dry_run else ""))
        return todo
    flagged = set_maintenance(conn, True) if maintenance else False
    if flagged:
        out("maintenance flag on")
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("set local lock_timeout = '10s'")
        cur.execute("set local statement_timeout = '300s'")
        ensure_history(cur)
        for f in todo:
            out(f"applying {f.path.name}")
            _set_role(cur, role)
            sql_text = f.path.read_text(encoding="utf-8")
            try:
                cur.execute(sql_text)
            except Exception as e:
                raise ToolError(f"{f.path.name} failed, nothing was applied: {type(e).__name__}") from e
            cur.execute("reset role")
            cur.execute(
                f"insert into {HISTORY} (version, name, statements) values (%s, %s, %s)",
                [f.version, f.name, [sql_text]],
            )
    out(f"applied {len(todo)} migration(s) in one transaction")
    if flagged:
        set_maintenance(conn, False)
        out("maintenance flag off")
    return todo


def migrate_down(conn, files: list[Migration], down_dir: Path, *, confirm: str, role: str | None = None,
                 out=print) -> Migration:
    """Apply the newest applied migration's down file and remove its history row."""
    with conn.cursor() as cur:
        applied = applied_versions(cur)
    conn.rollback()
    if not applied:
        raise ToolError("nothing to undo: no migration is recorded as applied")
    newest = max(applied)
    by_version = {f.version: f for f in files}
    if newest not in by_version:
        raise ToolError(f"REFUSED: the newest applied migration {newest} has no file in this checkout")
    target = by_version[newest]
    if confirm != newest:
        raise ToolError(f"REFUSED: --confirm must repeat the newest applied version, {newest}")
    down = down_dir / target.path.name
    if not down.is_file():
        raise ToolError(f"REFUSED: there is no down file for {target.path.name}")
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("set local lock_timeout = '10s'")
        cur.execute("set local statement_timeout = '300s'")
        out(f"applying down file {down.name}")
        _set_role(cur, role)
        try:
            cur.execute(down.read_text(encoding="utf-8"))
        except Exception as e:
            raise ToolError(f"{down.name} failed, nothing was changed: {type(e).__name__}") from e
        cur.execute("reset role")
        cur.execute(f"delete from {HISTORY} where version = %s", [newest])
    out(f"undid {target.path.name}")
    return target


def status(conn, files: list[Migration], out=print) -> None:
    with conn.cursor() as cur:
        applied = applied_versions(cur)
    conn.rollback()
    for f in files:
        out(f"{'applied' if f.version in applied else 'pending'}: {f.path.name}")
    for v in sorted(applied - {f.version for f in files}):
        out(f"applied but missing here: {v}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="migrate.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--env-file", required=True, help="env file with SUPABASE_DB_URL and SUPABASE_PROJECT_REF")
    p.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="folder holding migrations/ and migrations_down/")
    p.add_argument("--local", action="store_true", help="allow only a local database (no project ref needed)")
    p.add_argument("--role", help="run each file as this role (tests: the non-superuser migrator)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="list applied and pending migrations")
    up = sub.add_parser("up", help="apply pending migrations in one transaction")
    up.add_argument("--dry-run", action="store_true", help="list pending files, change nothing")
    up.add_argument("--maintenance", action="store_true", help="maintenance flag on while applying")
    down = sub.add_parser("down", help="undo the newest applied migration with its down file")
    down.add_argument("--confirm", required=True, help="the newest applied version, typed again")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    secrets: list[str] = []
    try:
        env = deploylib.load_env(args.env_file)
        secrets = deploylib.secret_values(env)
        files = read_migrations(args.dir / "migrations")
        # autocommit: every change below runs inside an explicit conn.transaction() block
        conn = deploylib.connect_from_env(env, local=args.local, autocommit=True)
        try:
            if args.command == "status":
                status(conn, files)
            elif args.command == "up":
                migrate_up(conn, files, role=args.role, dry_run=args.dry_run, maintenance=args.maintenance)
            else:
                migrate_down(conn, files, args.dir / "migrations_down", confirm=args.confirm, role=args.role)
        finally:
            conn.close()
    except ToolError as e:
        cause = e.__cause__
        detail = f" ({deploylib.describe_error(cause, secrets)})" if cause is not None else ""
        return deploylib.fail(deploylib.mask(str(e), secrets) + detail)
    except Exception as e:  # never a raw message: it can hold parts of the connection string
        return deploylib.fail("failed: " + deploylib.describe_error(e, secrets))
    return 0


if __name__ == "__main__":
    sys.exit(main())
