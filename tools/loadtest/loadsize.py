"""Size of each table and its indexes in a load-test database, largest first.

    python tools/loadtest/loadsize.py --name hub_load [--markdown]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "pgtest"))

import loadgen  # noqa: E402

import pgtest  # noqa: E402

QUERY = """
select n.nspname || '.' || c.relname as table_name,
       c.reltuples::bigint as rows,
       pg_table_size(c.oid) as table_bytes,
       pg_indexes_size(c.oid) as index_bytes,
       pg_total_relation_size(c.oid) as total_bytes
from pg_class c
join pg_namespace n on n.oid = c.relnamespace
where c.relkind = 'r' and n.nspname in ('private', 'app')
order by total_bytes desc, table_name
"""


def sizes(url: str) -> tuple[list[tuple], int]:
    with psycopg.connect(url) as conn:
        rows = conn.execute(QUERY).fetchall()
        total = conn.execute("select pg_database_size(current_database())").fetchone()[0]
    return rows, total


def mb(n: int) -> str:
    return f"{n / 1024 / 1024:.1f}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default=loadgen.DB_PREFIX)
    args = ap.parse_args(argv)
    url = pgtest._with_dbname(pgtest.server_url(), loadgen.check_name(args.name))
    rows, total = sizes(url)
    print("| Table | Rows | Table MB | Index MB | Total MB |")
    print("|---|---|---|---|---|")
    for name, n, t, i, all_ in rows:
        if all_ >= 64 * 1024:
            print(f"| {name} | {max(n, 0)} | {mb(t)} | {mb(i)} | {mb(all_)} |")
    print(f"| **database** | | | | **{mb(total)}** |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
