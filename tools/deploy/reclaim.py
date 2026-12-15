"""Give freed space back to the database: rewrite tables of the `private` schema with
VACUUM (FULL, ANALYZE), one at a time, each only when there is room for its copy.

usage:
  python tools/deploy/reclaim.py --env-file <path> [--check] [--tables a,b,c]
  python tools/deploy/reclaim.py --env-file <path> --yes [--tables a,b,c] [--limit-mb 490]
                                 [--margin 1.1] [--min-gain-mb 1]

Run by hand at night with the worker on hold, never by a workflow. Deleting rows frees space
inside a table's files only; the database's size falls when the table is rewritten. While a table
is rewritten, every read and write of it waits (VACUUM FULL holds ACCESS EXCLUSIVE on it).

- `--check` (the default without `--yes`) prints the plan from the current statistics and changes
  nothing at all, not even a plain vacuum.
- `--yes`, for each table in order: a plain `VACUUM (ANALYZE)` (fresh live and dead row counts and
  column widths, and trailing free pages go back), then the gate, then `VACUUM (FULL, ANALYZE)`,
  which also rebuilds the table's indexes.

The gate, per table. The rewrite writes a full copy of the live rows and rebuilt indexes beside the
old files until it ends, so it runs only when
    database size + margin x estimated copy < limit.
The copy is estimated from the statistics (`estimate_copy`): the live rows times their width for
the table's heap, the live chunks for its TOAST table, and every index and the other forks at their
current size (an upper bound). A row-count ratio alone would not do: right after a vacuum the
dead count is 0 while the freed space is still in the files. With no statistics (no live and no
dead rows counted, or a column never analysed) the copy counts the whole current size of that
part, the safe side. A table that fails the
gate is reported as STOP and skipped; the next one still runs. A table whose current size minus
the copy is under `--min-gain-mb` is skipped as not worth a rewrite. Because indexes count whole,
that gain is a low estimate (the rewrite usually gives back more, its rebuilt indexes included).

`--tables` takes names in the `private` schema, bare or as `private.<name>`; each must be a plain
lower-case identifier and an ordinary table owned by hub_api, else the run is refused before any
statement. Without it, the default list runs, smallest copy first so each rewrite makes room for
the next; tables of that list that do not exist are skipped with a line.

lock_timeout is 10 s (a busy table is skipped with a line, not waited for) and statement_timeout
15 min. An error on one table is reported by its type and SQLSTATE only and the run goes on. Exit
code 0 when no table errored (skips included), 1 when any did or the run was refused.

Env file keys as for migrate.py: SUPABASE_DB_URL (the migration role) and SUPABASE_PROJECT_REF;
with `--local`, a local database instead. The work runs as hub_api, the tables' owner, as the
migrations do, in autocommit (VACUUM cannot run inside a transaction). Nothing secret is printed.
"""

from __future__ import annotations

import argparse
import contextlib
import math
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import deploylib
from deploylib import ToolError

SCHEMA = "private"
ROLE = "hub_api"
# smallest copy first, so each rewrite makes room for the next
DEFAULT_TABLES = (
    "india_lead_id", "activity_event", "lead_dial", "call", "lead", "transcript_seen",
    "objection_exchange", "lead_persona", "call_analysis", "lead_item", "lead_insight",
)
NAME_RE = re.compile(r"[a-z_][a-z0-9_]{0,62}")
DEFAULT_LIMIT_MB = 490.0
DEFAULT_MARGIN = 1.1
MARGIN_MIN, MARGIN_MAX = 1.0, 2.0
DEFAULT_MIN_GAIN_MB = 1.0
LOCK_TIMEOUT = "10s"
STATEMENT_TIMEOUT = "15min"
MB = 1024 * 1024

PAGE = 8192
PAGE_HEADER = 24
TUPLE_HEADER = 24  # 23 bytes, aligned
LINE_POINTER = 4
TOAST_CHUNK = PAGE // 4  # a TOAST chunk is sized so that four fill a page

REWRITE, STOP, SKIP = "REWRITE", "STOP", "SKIP"


def mb(n: float) -> str:
    return f"{n / MB:.1f} MB"


# ---------------------------------------------------------------- arithmetic (no database)

@dataclass(frozen=True)
class TableStats:
    total: int  # pg_total_relation_size: heap, TOAST, every index, all forks
    heap: int  # the heap's main fork
    toast: int  # the TOAST table's main fork (0 without one)
    live_rows: int
    dead_rows: int
    toast_live: int
    toast_dead: int
    row_width: int | None  # bytes a live row takes in the heap; None when a column has no statistics
    fillfactor: int = 100


def estimate_copy(s: TableStats) -> int:
    """Bytes the rewritten table will take, estimated on the high side. The heap: live rows x row
    width, spread over pages at the fill factor; the TOAST table: live chunks x a quarter page;
    each capped at its current size. Indexes and the other forks count whole. With no live and
    no dead rows counted, the whole current size; with no column widths, the whole heap; with no
    TOAST chunks counted, the whole TOAST table: the safe side each time."""
    if s.live_rows + s.dead_rows <= 0:
        return s.total
    rest = max(s.total - s.heap - s.toast, 0)
    if s.row_width is None:
        heap = s.heap
    else:
        per_page = (PAGE - PAGE_HEADER) * max(min(s.fillfactor, 100), 10) / 100
        heap = min(s.heap, math.ceil(s.live_rows * s.row_width / per_page) * PAGE)
    if s.toast_live + s.toast_dead <= 0:
        toast = s.toast
    else:
        toast = min(s.toast, s.toast_live * TOAST_CHUNK)
    return rest + heap + toast


def gate(database: int, live_copy: int, limit: int, margin: float = DEFAULT_MARGIN) -> bool:
    """True when the rewrite fits: database + margin x copy stays under the limit."""
    if not MARGIN_MIN <= margin <= MARGIN_MAX:
        raise ValueError(f"the margin must be between {MARGIN_MIN} and {MARGIN_MAX}")
    return database + margin * live_copy < limit


@dataclass(frozen=True)
class Plan:
    total: int
    copy: int
    database: int
    limit: int
    margin: float
    min_gain: int

    @property
    def gain(self) -> int:
        return self.total - self.copy

    @property
    def room(self) -> int:
        return self.limit - self.database

    @property
    def decision(self) -> str:
        if self.gain < self.min_gain:
            return SKIP
        return REWRITE if gate(self.database, self.copy, self.limit, self.margin) else STOP

    def line(self, label: str) -> str:
        reason = {REWRITE: "REWRITE",
                  STOP: "STOP (not enough room for the copy; skipped)",
                  SKIP: f"SKIP (gain under {mb(self.min_gain)}; not worth a rewrite)"}[self.decision]
        return (f"{label}: total {mb(self.total)}, estimated copy {mb(self.copy)}, gain {mb(self.gain)};"
                f" room {mb(self.room)} (limit {mb(self.limit)} - database {mb(self.database)}),"
                f" needs {mb(self.margin * self.copy)}: {reason}")


def parse_tables(text: str | None) -> tuple[list[str], bool]:
    """Table names (without the schema) and whether they were given. Refuses an empty entry, a
    schema other than `private` and any name that is not a plain lower-case identifier."""
    if text is None:
        return list(DEFAULT_TABLES), False
    names: list[str] = []
    for raw in text.split(","):
        item = raw.strip()
        parts = item.split(".")
        if len(parts) == 2 and parts[0] == SCHEMA:
            name = parts[1]
        elif len(parts) == 1:
            name = parts[0]
        else:
            raise ToolError(f"REFUSED: only tables of the {SCHEMA} schema, as <name> or {SCHEMA}.<name>")
        if not NAME_RE.fullmatch(name):
            raise ToolError("REFUSED: a table name must be a plain lower-case identifier (a-z, 0-9, _)")
        if name not in names:
            names.append(name)
    if not names:
        raise ToolError("REFUSED: no table named")
    return names, True


# ---------------------------------------------------------------- database

def prepare_session(conn, lock_timeout: str | None = None) -> None:
    """As the tables' owner, names fully qualified, and both timeouts."""
    lock_timeout = lock_timeout or LOCK_TIMEOUT
    conn.execute(f"set role {ROLE}")
    conn.execute("set search_path = ''")
    conn.execute(f"set statement_timeout = '{STATEMENT_TIMEOUT}'")
    conn.execute(f"set lock_timeout = '{lock_timeout}'")


def resolve(conn, names: Sequence[str], explicit: bool, out=print) -> list[tuple[str, int]]:
    """(name, oid) of each named table in the given order, read from the catalog. A named table
    that is missing (or not an ordinary table) refuses the run when the names were given, and is
    skipped with a line for the default list. A table not owned by hub_api refuses the run."""
    rows = conn.execute(
        "select c.relname, c.oid, c.relowner = (select r.oid from pg_catalog.pg_roles r where r.rolname = %s)"
        "  from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid = c.relnamespace"
        " where n.nspname = %s and c.relkind = 'r' and c.relname = any(%s)",
        [ROLE, SCHEMA, list(names)]).fetchall()
    found = {name: (int(oid), owned) for name, oid, owned in rows}
    missing = [n for n in names if n not in found]
    if missing and explicit:
        raise ToolError(f"REFUSED: no such table in {SCHEMA}: {', '.join(missing)}; nothing was changed")
    foreign = [n for n in names if n in found and not found[n][1]]
    if foreign:
        raise ToolError(f"REFUSED: not owned by {ROLE}: {', '.join(foreign)}; nothing was changed")
    result = []
    for n in names:
        if n in found:
            result.append((n, found[n][0]))
        else:
            out(f"{SCHEMA}.{n}: not found, skipped")
    return result


def database_size(conn) -> int:
    return int(conn.execute("select pg_catalog.pg_database_size(pg_catalog.current_database())").fetchone()[0])


def table_stats(conn, oid: int) -> TableStats:
    row = conn.execute(
        "select pg_catalog.pg_total_relation_size(c.oid), pg_catalog.pg_relation_size(c.oid),"
        " coalesce(pg_catalog.pg_relation_size(nullif(c.reltoastrelid, 0)), 0),"
        " coalesce(s.n_live_tup, 0), coalesce(s.n_dead_tup, 0),"
        " coalesce(ts.n_live_tup, 0), coalesce(ts.n_dead_tup, 0),"
        " (select case when pg_catalog.count(*) filter (where st.attname is null) > 0 then null"
        "              else coalesce(pg_catalog.sum(st.avg_width + case a.attalign when 'd' then 7"
        "                   when 'i' then 3 when 's' then 1 else 0 end), 0) end"
        "    from pg_catalog.pg_attribute a"
        "    left join pg_catalog.pg_stats st on st.schemaname = n.nspname and st.tablename = c.relname"
        "         and st.attname = a.attname and not st.inherited"
        "   where a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped),"
        " coalesce((select o.option_value::int from pg_catalog.pg_options_to_table(c.reloptions) o"
        "            where o.option_name = 'fillfactor'), 100)"
        "  from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid = c.relnamespace"
        "  left join pg_catalog.pg_stat_all_tables s on s.relid = c.oid"
        "  left join pg_catalog.pg_stat_all_tables ts on ts.relid = c.reltoastrelid"
        " where c.oid = %s",
        [oid]).fetchone()
    if row is None:
        raise ToolError("the table is gone")
    total, heap, toast, live, dead, tlive, tdead, width, fillfactor = row
    row_width = None if width is None else (int(width) + TUPLE_HEADER + 7) // 8 * 8 + LINE_POINTER
    return TableStats(int(total), int(heap), int(toast), int(live), int(dead), int(tlive), int(tdead),
                      row_width, int(fillfactor))


def vacuum(conn, name: str, *, full: bool) -> None:
    from psycopg import sql

    options = sql.SQL("(full, analyze)" if full else "(analyze)")
    conn.execute(sql.SQL("vacuum {} {}").format(options, sql.Identifier(SCHEMA, name)))


def failure(e: BaseException) -> str:
    """Type and SQLSTATE only: a database message can quote row data or connection details."""
    state = getattr(getattr(e, "diag", None), "sqlstate", None) or getattr(e, "sqlstate", None)
    return f"{type(e).__name__}, SQLSTATE {state}" if state else type(e).__name__


class Session:
    """The connection, replaced through `reconnect` when it breaks between tables."""

    def __init__(self, conn, reconnect: Callable[[], object] | None = None,
                 lock_timeout: str | None = None) -> None:
        self.conn = conn
        self._reconnect = reconnect
        self._lock_timeout = lock_timeout

    def ready(self):
        if self.conn.closed or self.conn.broken:
            if self._reconnect is None:
                raise ToolError("the connection was lost")
            with contextlib.suppress(Exception):  # already broken; the new connection is what matters
                self.conn.close()
            self.conn = self._reconnect()
            prepare_session(self.conn, self._lock_timeout)
        return self.conn

    def close(self) -> None:
        self.conn.close()


def run(session: Session, tables: Sequence[tuple[str, int]], *, limit: int, margin: float = DEFAULT_MARGIN,
        min_gain: int = int(DEFAULT_MIN_GAIN_MB * MB), act: bool, out=print) -> int:
    """Plan (and with `act`, do) each table in order. Returns 1 when any table errored, else 0."""
    import psycopg

    if not MARGIN_MIN <= margin <= MARGIN_MAX:
        raise ToolError(f"the margin must be between {MARGIN_MIN} and {MARGIN_MAX}")
    before = database_size(session.ready())
    out(f"{'RECLAIM' if act else 'CHECK ONLY'}: limit {mb(limit)}, margin {margin:.2f},"
        f" minimum gain {mb(min_gain)}, database {mb(before)}")
    errors = 0
    for name, oid in tables:
        label = f"{SCHEMA}.{name}"
        try:
            conn = session.ready()
            if act:
                vacuum(conn, name, full=False)
            stats = table_stats(conn, oid)
            plan = Plan(total=stats.total, copy=estimate_copy(stats), database=database_size(conn),
                        limit=limit, margin=margin, min_gain=min_gain)
            out(plan.line(label))
            if plan.decision != REWRITE or not act:
                continue
            vacuum(conn, name, full=True)
            after = table_stats(conn, oid)
            out(f"  rewritten: total {mb(after.total)} (was {mb(plan.total)}), database {mb(database_size(conn))}")
        except psycopg.errors.LockNotAvailable:
            out(f"{label}: BUSY (its lock was not granted within the lock timeout); skipped")
        except Exception as e:
            errors += 1
            out(f"{label}: ERROR ({failure(e)}); skipped")
    try:
        after_db = database_size(session.ready())
        out(f"database before {mb(before)}, after {mb(after_db)}: returned {mb(before - after_db)}")
    except Exception as e:
        errors += 1
        out(f"database size after the run unknown ({failure(e)})")
    if not act:
        out("check only: nothing was changed")
    return 1 if errors else 0


# ---------------------------------------------------------------- command line

def _margin(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a number") from None
    if not MARGIN_MIN <= value <= MARGIN_MAX:
        raise argparse.ArgumentTypeError(f"must be between {MARGIN_MIN} and {MARGIN_MAX}")
    return value


def _positive(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a number") from None
    if not value > 0 or math.isinf(value):
        raise argparse.ArgumentTypeError("must be above 0")
    return value


def _not_negative(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a number") from None
    if not value >= 0 or math.isinf(value):
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="reclaim.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--env-file", required=True, help="env file with SUPABASE_DB_URL and SUPABASE_PROJECT_REF")
    p.add_argument("--local", action="store_true", help="allow only a local database (tests)")
    p.add_argument("--tables", help=f"comma-separated tables of {SCHEMA} (default: the built-in list)")
    p.add_argument("--limit-mb", type=_positive, default=DEFAULT_LIMIT_MB,
                   help="database size plus margin x copy must stay under this (default 490)")
    p.add_argument("--margin", type=_margin, default=DEFAULT_MARGIN,
                   help="factor on the estimated copy, 1.0 to 2.0 (default 1.1)")
    p.add_argument("--min-gain-mb", type=_not_negative, default=DEFAULT_MIN_GAIN_MB,
                   help="skip a table that would shrink by less than this (default 1)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="print the plan, change nothing (the default)")
    mode.add_argument("--yes", action="store_true", help="vacuum and rewrite the tables that pass the gate")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    secrets: list[str] = []
    try:
        names, explicit = parse_tables(args.tables)
        env = deploylib.load_env(args.env_file)
        secrets = deploylib.secret_values(env)

        def connect():
            return deploylib.connect_from_env(env, local=args.local, autocommit=True)

        session = Session(connect(), reconnect=connect)
        try:
            prepare_session(session.conn)
            tables = resolve(session.conn, names, explicit)
            return run(session, tables, limit=int(args.limit_mb * MB), margin=args.margin,
                       min_gain=int(args.min_gain_mb * MB), act=args.yes)
        finally:
            session.close()
    except ToolError as e:
        return deploylib.fail(deploylib.mask(str(e), secrets))
    except Exception as e:  # never a raw message: it can hold parts of the connection string
        return deploylib.fail("failed: " + failure(e))


if __name__ == "__main__":
    sys.exit(main())
