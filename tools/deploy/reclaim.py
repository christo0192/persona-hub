"""Give back the space of private.lead_insight's dropped search column (migration
20261221002800_search_text_index): drop the search index, rewrite the table with VACUUM FULL, and
put the index back, always, from its own definition read before the drop.

usage:
  python tools/deploy/reclaim.py --env-file <path> --check
  python tools/deploy/reclaim.py --env-file <path> --yes [--limit-mb 490]

Run by hand at night with the worker stopped, never by a workflow. While it runs, reads and writes
of lead_insight wait (VACUUM FULL holds ACCESS EXCLUSIVE on the table), and search has no index
until the last step.

- `--check` prints the gate's numbers and whether the index is there, and changes nothing.
- `--yes` does the work:
  1. refuses, changing nothing, when private.lead_insight_search_idx is missing (its definition is
     read with pg_get_indexdef before anything is dropped, so this tool holds no copy of it);
  2. the gate: the database's size plus the estimated copy must be under --limit-mb (default 490),
     else it stops having changed nothing. The rewrite writes a new heap, TOAST table and primary
     key beside the old ones until it ends; the estimated copy is the table's total size without
     the search index (an upper bound: dead rows and the dropped column are not copied);
  3. lock_timeout 10 s, drop index, VACUUM FULL private.lead_insight;
  4. in a `finally`, whatever happened: when the index is missing, it is created again from the
     definition read in step 1 (waiting for its lock as long as needed), on a new connection if
     the first one broke, and checked against that definition;
  5. sizes before and after.

Env file keys as for migrate.py: SUPABASE_DB_URL (the migration role) and SUPABASE_PROJECT_REF;
with `--local`, a local database instead. The work runs as hub_api, the table's owner, as the
migrations do, in autocommit (VACUUM cannot run inside a transaction). Nothing secret is printed.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass

import deploylib
from deploylib import ToolError

TABLE = "private.lead_insight"
INDEX = "private.lead_insight_search_idx"
VACUUM_SQL = "vacuum full private.lead_insight"
DEFAULT_LIMIT_MB = 490.0
LOCK_TIMEOUT = "10s"
STATEMENT_TIMEOUT = "15min"
MB = 1024 * 1024


@dataclass(frozen=True)
class Sizes:
    database: int
    table_total: int  # heap, TOAST and every index of lead_insight
    table: int  # heap and TOAST
    search_index: int  # 0 when the index is missing

    def lines(self) -> list[str]:
        return [f"  database                {mb(self.database)}",
                f"  lead_insight in all     {mb(self.table_total)}",
                f"  heap and TOAST          {mb(self.table)}",
                f"  search index            {mb(self.search_index)}"]


@dataclass(frozen=True)
class Gate:
    database: int
    copy: int
    limit: int

    @property
    def total(self) -> int:
        return self.database + self.copy

    @property
    def ok(self) -> bool:
        return self.total < self.limit

    def line(self) -> str:
        verdict = "PASS" if self.ok else "STOP"
        return (f"gate: database {mb(self.database)} + estimated copy {mb(self.copy)} = {mb(self.total)}"
                f" against the limit {mb(self.limit)}: {verdict}")


def mb(n: int) -> str:
    return f"{n / MB:.1f} MB"


def prepare_session(conn) -> None:
    """Settings of every connection this tool uses: as the table's owner, names fully qualified
    (so pg_get_indexdef qualifies everything), and a bound on any one statement."""
    conn.execute("set role hub_api")
    conn.execute("set search_path = ''")
    conn.execute(f"set statement_timeout = '{STATEMENT_TIMEOUT}'")


def sizes(conn) -> Sizes:
    row = conn.execute(
        "select pg_catalog.pg_database_size(pg_catalog.current_database()),"
        " pg_catalog.pg_total_relation_size(%s::regclass), pg_catalog.pg_table_size(%s::regclass),"
        " coalesce(pg_catalog.pg_relation_size(pg_catalog.to_regclass(%s)), 0)",
        [TABLE, TABLE, INDEX]).fetchone()
    return Sizes(*row)


def gate(s: Sizes, limit_bytes: int) -> Gate:
    return Gate(database=s.database, copy=s.table_total - s.search_index, limit=limit_bytes)


def index_definition(conn) -> str | None:
    row = conn.execute("select pg_catalog.pg_get_indexdef(pg_catalog.to_regclass(%s))", [INDEX]).fetchone()
    return row[0] if row else None


def check(conn, limit_bytes: int, out=print) -> int:
    definition = index_definition(conn)
    out(f"search index: {'present' if definition else 'MISSING'}")
    s = sizes(conn)
    for line in s.lines():
        out(line)
    out(gate(s, limit_bytes).line())
    out("check only: nothing was changed")
    return 0


def put_index_back(conn, definition: str, reconnect: Callable[[], object] | None, out=print) -> None:
    """Create the index from `definition` when it is missing, then check it. A broken connection
    is replaced by a new one from `reconnect`."""
    fresh = None
    try:
        try:
            if conn.closed or conn.broken:
                raise ToolError("the connection was lost")
            missing = index_definition(conn) is None
        except Exception:
            if reconnect is None:
                raise
            out("the connection was lost: putting the index back on a new connection")
            conn = fresh = reconnect()
            prepare_session(conn)
            missing = index_definition(conn) is None
        if missing:
            conn.execute("set lock_timeout = 0")  # wait for writers to finish; readers are not blocked
            conn.execute(definition)
            out("search index created again from its definition")
        if index_definition(conn) != definition:
            raise ToolError("the search index does not match its definition after the run")
        out("search index present, definition unchanged")
    finally:
        if fresh is not None:
            fresh.close()


def reclaim(conn, limit_bytes: int, *, reconnect: Callable[[], object] | None = None,
            lock_timeout: str = LOCK_TIMEOUT, out=print) -> int:
    """The work of `--yes` on a prepared autocommit connection. 0 done, 1 stopped by the gate.
    Raises ToolError when the index is missing at the start (nothing changed) or cannot be put
    back, and the database error when a step fails (the index is put back first)."""
    definition = index_definition(conn)
    if definition is None:
        raise ToolError(f"REFUSED: the index {INDEX} is missing; nothing was changed (create it first)")
    before = sizes(conn)
    out("before:")
    for line in before.lines():
        out(line)
    g = gate(before, limit_bytes)
    out(g.line())
    if not g.ok:
        out("STOP: not enough room for the rewrite; nothing was changed")
        return 1
    try:
        conn.execute(f"set lock_timeout = '{lock_timeout}'")
        conn.execute(f"drop index {INDEX}")
        out(f"dropped {INDEX}")
        conn.execute(VACUUM_SQL)
        out(f"rewrote {TABLE}")
    finally:
        try:
            put_index_back(conn, definition, reconnect, out=out)
        except Exception as e:
            raise ToolError(f"THE SEARCH INDEX COULD NOT BE PUT BACK ({type(e).__name__}); create it by hand: "
                            + definition) from e
    after = sizes(conn)
    out("after:")
    for line in after.lines():
        out(line)
    out(f"returned {mb(before.database - after.database)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="reclaim.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--env-file", required=True, help="env file with SUPABASE_DB_URL and SUPABASE_PROJECT_REF")
    p.add_argument("--local", action="store_true", help="allow only a local database (tests)")
    p.add_argument("--limit-mb", type=float, default=DEFAULT_LIMIT_MB,
                   help="the database size plus the estimated copy must stay under this (default 490)")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="print the gate's numbers, change nothing")
    mode.add_argument("--yes", action="store_true", help="drop the index, rewrite the table, put the index back")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    secrets: list[str] = []
    try:
        env = deploylib.load_env(args.env_file)
        secrets = deploylib.secret_values(env)

        def connect():
            return deploylib.connect_from_env(env, local=args.local, autocommit=True)

        conn = connect()
        try:
            prepare_session(conn)
            limit = int(args.limit_mb * MB)
            if args.check:
                return check(conn, limit)
            return reclaim(conn, limit, reconnect=connect)
        finally:
            conn.close()
    except ToolError as e:
        cause = e.__cause__
        detail = f" ({deploylib.describe_error(cause, secrets)})" if cause is not None else ""
        return deploylib.fail(deploylib.mask(str(e), secrets) + detail)
    except Exception as e:  # never a raw message: it can hold parts of the connection string
        return deploylib.fail("failed: " + deploylib.describe_error(e, secrets))


if __name__ == "__main__":
    sys.exit(main())
