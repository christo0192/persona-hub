"""Rehearse a deploy on a scratch database: every migration up, every down file, up again,
with the closed-door database checks after each up.

usage:
  python tools/deploy/rehearse.py [--keep]

The scratch database `hub_rehearse_<pid>` is made on the test server (HUB_TEST_DATABASE_URL,
else the project-local server of tools/pgtest), given the Supabase emulation, and dropped at
the end (unless --keep). Migrations run through migrate.py as the non-superuser migrator role,
exactly as the deploy applies them, so the rehearsal also tests the tool. Used by
.github/workflows/deploy-db.yml before anything touches the hosted project.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import deploylib
import migrate
import verify

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "pgtest"))
import pgtest  # noqa: E402

MIGRATOR = pgtest.MIGRATOR_ROLE


def _url_of(conninfo: str) -> deploylib.DbUrl:
    from psycopg.conninfo import conninfo_to_dict

    d = conninfo_to_dict(conninfo)
    return deploylib.DbUrl(
        user=str(d.get("user") or "postgres"),
        password=str(d.get("password") or ""),
        host=str(d.get("host") or "127.0.0.1"),
        port=int(d.get("port") or 5432),
        dbname=str(d.get("dbname") or "postgres"),
        sslmode=str(d.get("sslmode") or "prefer"),
    )


def rehearse(server: str, name: str, *, migrations_dir: Path = migrate.DEFAULT_DIR, out=print) -> int:
    db_url = pgtest.create_database(server, name)
    pgtest.bootstrap(db_url)
    db = _url_of(db_url)
    deploylib.check_local(db)
    files = migrate.read_migrations(migrations_dir / "migrations")
    conn = deploylib.connect(db, [db.password], autocommit=True)
    failed = 0
    try:
        out("-- up")
        migrate.migrate_up(conn, files, role=MIGRATOR, out=out)
        failed += verify.report(verify.database_checks(conn), out=out)
        out("-- down, newest first")
        for _ in range(len(files)):
            with conn.cursor() as cur:
                newest = max(migrate.applied_versions(cur))
            migrate.migrate_down(
                conn, files, migrations_dir / "migrations_down", confirm=newest, role=MIGRATOR, out=out
            )
        with conn.cursor() as cur:
            left = migrate.applied_versions(cur)
            cur.execute("select count(*) from pg_namespace where nspname = any(%s)", [list(migrate.APP_SCHEMAS)])
            schemas_left = cur.fetchone()[0]
        out(f"after every down file: {len(left)} recorded, {schemas_left} app schemas left")
        if left or schemas_left:
            out("FAIL  the down files did not undo everything")
            failed += 1
        out("-- up again")
        migrate.migrate_up(conn, files, role=MIGRATOR, out=out)
        failed += verify.report(verify.database_checks(conn), out=out)
    finally:
        conn.close()
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="rehearse.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--keep", action="store_true", help="keep the scratch database")
    args = p.parse_args(argv)
    server = pgtest.server_url()
    name = f"hub_rehearse_{os.getpid()}"
    try:
        return rehearse(server, name)
    except deploylib.ToolError as e:
        cause = f" ({deploylib.describe_error(e.__cause__, [])})" if e.__cause__ else ""
        return deploylib.fail(str(e) + cause)
    finally:
        if not args.keep:
            pgtest.drop_database(server, name)


if __name__ == "__main__":
    sys.exit(main())
