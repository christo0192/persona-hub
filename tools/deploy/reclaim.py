"""Give freed space back to the database: rebuild the indexes and rewrite the tables of the
`private` schema, one at a time, each only when there is room for its copy.

usage:
  python tools/deploy/reclaim.py --env-file <path> [--check] [--tables a,b,c]
  python tools/deploy/reclaim.py --env-file <path> --yes [--tables a,b,c] [--limit-mb 490]
                                 [--margin 1.1] [--min-gain-mb 1]

Run by hand at night with the worker on hold, never by a workflow. Deleting rows frees space
inside a table's files only; the database's size falls when the table is rewritten. While one of its
indexes is rebuilt, and while the table itself is rewritten, every read and write of it may wait.

- `--check` (the default without `--yes`) prints the plan from the current statistics and changes
  nothing at all, not even a plain vacuum.
- `--yes`:
  1. a plain `VACUUM (ANALYZE)` of every table (fresh row counts and column widths; trailing free
     pages go back);
  2. then, again and again, the remaining table with the smallest estimated copy, measured afresh,
     so each rewrite makes room for the next:
     a. its indexes, smallest first: `REINDEX INDEX` of each index of 1 MB or more whose rebuild
        fits (database + margin x index size < limit: a rebuild needs room for that one index);
        an index that does not fit is reported and left; invalid or not-ready indexes are left out;
     b. measured again (the indexes' sizes are now fair figures), then the gate below and
        `VACUUM (FULL, ANALYZE)`;
  3. one more pass over the tables the gate stopped, since the rewrites may have made room.

The gate. A rewrite writes a full copy of the live rows and the rebuilt indexes beside the old
files until it ends, so it runs only when
    database size + margin x estimated copy < limit.
The copy is estimated on the high side from the statistics (`estimate_copy`): for the heap, the
live rows (the greater of `n_live_tup` and `reltuples`) at whole rows per page, with room for one
wide row lost at the end of every page (rows differ in width); for the TOAST table, the live
chunks at a quarter page each; indexes and other forks at their current size.
A row-count ratio alone would not do: right after a vacuum the dead count is 0 while the freed
space is still in the files. No live rows counted for a heap that is not empty, no column widths,
or rows wider than a page: that part counts at its whole size. A table that fails the gate is
reported as STOP; one whose size minus the copy is under `--min-gain-mb` is skipped as not worth a
rewrite. `--limit-mb` may not exceed 495.

Each rebuild and rewrite is checked: the file of the index or table must be new afterwards, and a
server warning during it (a vacuum the role may not run only warns) makes it an ERROR. Server
notices are shown by severity and SQLSTATE only.

`--tables` takes names in the `private` schema, bare or as `private.<name>`; each must be a plain
lower-case identifier and an ordinary table owned by hub_api, else the run is refused before any
statement. Without it, the built-in list runs; tables of that list that do not exist are skipped.

Safety: the transaction-mode pooler's port is refused, the session's role, timeouts and backend are
read back twice before anything else and again before each table, and `--yes` refuses to start
while another VACUUM, REINDEX or CREATE INDEX of this database runs. lock_timeout is 10 s (a busy
table or index is skipped with a line) and statement_timeout 15 min. An error on one table is
reported by its type and SQLSTATE and the run goes on; a lost connection stops the whole run (a
rewrite may still be running on the server). Exit code 0 when no table errored (skips included),
1 when any did, the connection was lost, or the run was refused.

Env file keys as for migrate.py: SUPABASE_DB_URL (the migration role) and SUPABASE_PROJECT_REF;
with `--local`, a local database instead. The work runs as hub_api, the tables' owner, as the
migrations do, in autocommit (VACUUM cannot run inside a transaction). Nothing secret is printed.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass

import deploylib
from deploylib import ToolError

SCHEMA = "private"
ROLE = "hub_api"
DEFAULT_TABLES = (
    "india_lead_id", "activity_event", "lead_dial", "call", "lead", "transcript_seen",
    "objection_exchange", "lead_persona", "call_analysis", "lead_item", "lead_insight",
)
NAME_RE = re.compile(r"[a-z_][a-z0-9_]{0,62}")
DEFAULT_LIMIT_MB = 490.0
MAX_LIMIT_MB = 495.0
DEFAULT_MARGIN = 1.1
MARGIN_MIN, MARGIN_MAX = 1.0, 2.0
DEFAULT_MIN_GAIN_MB = 1.0
LOCK_TIMEOUT = "10s"
STATEMENT_TIMEOUT = "15min"
TRANSACTION_POOLER_PORT = 6543
MB = 1024 * 1024
INDEX_MIN = MB  # smaller indexes are not rebuilt on their own

PAGE = 8192
PAGE_HEADER = 24
TUPLE_HEADER = 23  # before the null bitmap
LINE_POINTER = 4
MAX_TUPLES_PER_PAGE = 291
TOAST_CHUNK = PAGE // 4  # a TOAST chunk is sized so that four fill a page
WIDE_ROW = PAGE // 4  # about the widest row kept in the heap: wider ones have values moved to TOAST

REWRITE, STOP, SKIP, REINDEX = "REWRITE", "STOP", "SKIP", "REINDEX"
QUIET_SEVERITIES = frozenset({"DEBUG", "LOG", "INFO", "NOTICE"})


def mb(n: float) -> str:
    return f"{n / MB:.1f} MB"


def maxalign(n: int) -> int:
    return (n + 7) // 8 * 8


# ---------------------------------------------------------------- arithmetic (no database)

@dataclass(frozen=True)
class TableStats:
    total: int  # pg_total_relation_size: heap, TOAST, every index, all forks
    heap: int  # the heap's main fork
    toast: int  # the TOAST table's main fork (0 without one)
    n_live: int  # pg_stat n_live_tup
    reltuples: float  # pg_class.reltuples (-1: never counted)
    toast_n_live: int = 0
    toast_reltuples: float = -1
    data_width: int | None = None  # bytes of a row's columns (with alignment); None when a column has no statistics
    natts: int = 1
    fillfactor: int = 100

    @property
    def live_rows(self) -> int:
        return max(self.n_live, math.ceil(self.reltuples))

    @property
    def toast_live(self) -> int:
        return max(self.toast_n_live, math.ceil(self.toast_reltuples))

    @property
    def row_width(self) -> int | None:
        """Bytes a row takes in a page: header with a null bitmap, data, line pointer."""
        if self.data_width is None:
            return None
        header = maxalign(TUPLE_HEADER + (self.natts + 7) // 8)
        return maxalign(header + self.data_width) + LINE_POINTER


def usable_page(fillfactor: int) -> int:
    """Bytes of a page that a rewrite fills with rows at this fill factor."""
    ff = max(min(fillfactor, 100), 10)
    return PAGE - PAGE_HEADER - PAGE * (100 - ff) // 100


def estimate_heap(s: TableStats) -> int:
    """The rewritten heap on the high side: the greater of two counts. Whole rows of the average
    width per page (at most the page's tuple limit); and the rows' bytes when every page ends with
    a gap just too small for a wide row, since rows differ in width. Whole heap when the width is
    unknown, or when the average row or the fill factor leaves no room for that reasoning."""
    width = s.row_width
    usable = usable_page(s.fillfactor)
    filled = usable - WIDE_ROW
    if width is None or width > usable or filled < WIDE_ROW // 2:
        return s.heap
    per_page = min(MAX_TUPLES_PER_PAGE, max(1, usable // width))
    pages = max(math.ceil(s.live_rows / per_page), math.ceil(s.live_rows * width / filled))
    return min(s.heap, pages * PAGE)


def estimate_copy(s: TableStats) -> int:
    """Bytes the rewritten table will take, on the high side (module docstring)."""
    if s.live_rows <= 0 and s.heap > 0:
        return s.total  # no live rows counted for a heap with pages: unknown
    rest = max(s.total - s.heap - s.toast, 0)
    if s.toast_live <= 0:
        toast = s.toast  # nothing counted: the whole TOAST table (0 when empty)
    else:
        toast = min(s.toast, s.toast_live * TOAST_CHUNK)
    return rest + estimate_heap(s) + toast


def unreliable(s: TableStats) -> str | None:
    """Why the statistics behind an estimate look doubtful, or None."""
    if s.live_rows <= 0 and s.heap > 0:
        return "no live rows counted"
    if s.data_width is None and s.heap > 0:
        return "no column widths (never analysed)"
    if s.reltuples < 0 and s.heap > 0:
        return "never vacuumed or analysed"
    low, high = sorted((s.n_live, max(math.ceil(s.reltuples), 0)))
    if high - low > 100 and high > 2 * low:
        return f"row counts disagree ({s.n_live} counted, {max(math.ceil(s.reltuples), 0)} estimated)"
    return None


def gate(database: int, size: float, limit: int, margin: float = DEFAULT_MARGIN) -> bool:
    """True when a copy of `size` fits: database + margin x size stays under the limit."""
    if not MARGIN_MIN <= margin <= MARGIN_MAX:
        raise ValueError(f"the margin must be between {MARGIN_MIN} and {MARGIN_MAX}")
    return database + margin * size < limit


def index_decision(size: int, database: int, limit: int, margin: float) -> str:
    if size < INDEX_MIN:
        return SKIP
    return REINDEX if gate(database, size, limit, margin) else STOP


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
                  STOP: "STOP (not enough room for the copy)",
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
        parts = raw.strip().split(".")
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
    return names, True


# ---------------------------------------------------------------- the session

class ConnectionLost(Exception):
    """The connection broke during a statement: stop everything."""


class StepFailed(Exception):
    """A statement ran but did not do its work; the message is safe to print."""


def failure(e: BaseException) -> str:
    """Type and SQLSTATE only: a database message can quote row data or connection details."""
    state = getattr(getattr(e, "diag", None), "sqlstate", None) or getattr(e, "sqlstate", None)
    return f"{type(e).__name__}, SQLSTATE {state}" if state else type(e).__name__


def prepare_session(conn, lock_timeout: str | None = None) -> None:
    """As the tables' owner, names fully qualified, and both timeouts."""
    conn.execute(f"set role {ROLE}")
    conn.execute("set search_path = ''")
    conn.execute(f"set statement_timeout = '{STATEMENT_TIMEOUT}'")
    conn.execute(f"set lock_timeout = '{lock_timeout or LOCK_TIMEOUT}'")


def _one(conn, query: str):
    return conn.execute(query).fetchone()[0]


def read_session(conn) -> tuple:
    """The role, both timeouts and the backend, each read in its own statement."""
    return (_one(conn, "select current_user"), _one(conn, "show lock_timeout"),
            _one(conn, "show statement_timeout"), _one(conn, "select pg_catalog.pg_backend_pid()"))


def verify_session(conn, lock_timeout: str | None = None) -> int:
    """Read the session back twice; refuse unless both reads agree with what was set. Through a
    transaction-mode pooler the statements land on other backends and the settings are lost.
    Returns the backend pid."""
    first, second = read_session(conn), read_session(conn)
    expected = (ROLE, lock_timeout or LOCK_TIMEOUT, STATEMENT_TIMEOUT)
    if first != second or tuple(first[:3]) != expected:
        raise ToolError("REFUSED: the session's role and timeouts did not hold (a transaction-mode pooler?);"
                        " nothing was changed")
    return int(first[3])


class Session:
    """One prepared connection, its server notices, and the checks made before each table."""

    def __init__(self, conn) -> None:
        self.conn = conn
        self.notices: list[tuple[str, str]] = []
        self.pid: int | None = None
        self.lock_timeout = LOCK_TIMEOUT
        conn.add_notice_handler(self._notice)

    def _notice(self, diag) -> None:
        self.notices.append((diag.severity_nonlocalized or diag.severity or "?", diag.sqlstate or "?"))

    def prepare(self) -> None:
        self.lock_timeout = LOCK_TIMEOUT
        prepare_session(self.conn, self.lock_timeout)
        self.pid = verify_session(self.conn, self.lock_timeout)

    @property
    def lost(self) -> bool:
        return bool(self.conn.closed or self.conn.broken)

    def check(self) -> None:
        """Before each table: still the same backend, role and lock timeout."""
        try:
            now = read_session(self.conn)
        except Exception:
            if self.lost:
                raise ConnectionLost("the check before a table") from None
            raise
        if (now[0], now[1], now[2], int(now[3])) != (ROLE, self.lock_timeout, STATEMENT_TIMEOUT, self.pid):
            raise ToolError("the session's role, timeouts or backend changed during the run; stopped")

    def maintain(self, statement, out=print) -> None:
        """Run a VACUUM or REINDEX; show its server notices; a warning makes it fail."""
        self.notices.clear()
        try:
            self.conn.execute(statement)
        finally:
            for severity, state in self.notices:
                out(f"    server {severity} {state}")
        if any(sev not in QUIET_SEVERITIES for sev, _ in self.notices):
            raise StepFailed("the server warned; it may not have done the work")


def other_maintenance(conn) -> list[tuple[str, int]]:
    """VACUUM, VACUUM FULL, CLUSTER, REINDEX or CREATE INDEX running in this database in other
    client sessions. Autovacuum is not counted: its workers run without a user. Fixed labels:
    without the right to read other sessions' statistics the command column is empty."""
    rows = conn.execute(
        "with d as (select d.oid from pg_catalog.pg_database d where d.datname = pg_catalog.current_database())"
        " select 'VACUUM', p.pid from pg_catalog.pg_stat_progress_vacuum p"
        "   left join pg_catalog.pg_stat_activity a on a.pid = p.pid"
        "  where p.datid = (select oid from d) and p.pid <> pg_catalog.pg_backend_pid() and a.usesysid is not null"
        " union all select 'VACUUM FULL or CLUSTER', p.pid from pg_catalog.pg_stat_progress_cluster p"
        "  where p.datid = (select oid from d) and p.pid <> pg_catalog.pg_backend_pid()"
        " union all select 'CREATE INDEX or REINDEX', p.pid from pg_catalog.pg_stat_progress_create_index p"
        "  where p.datid = (select oid from d) and p.pid <> pg_catalog.pg_backend_pid()").fetchall()
    return [(str(kind), int(pid)) for kind, pid in rows]


# ---------------------------------------------------------------- catalog and statistics

def resolve(conn, names: Sequence[str], explicit: bool, out=print) -> list[tuple[str, int]]:
    """(name, oid) of each named table, read from the catalog. A named table that is missing (or
    not an ordinary table) refuses the run when the names were given, and is skipped with a line
    for the built-in list. A table not owned by hub_api refuses the run."""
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
    return int(_one(conn, "select pg_catalog.pg_database_size(pg_catalog.current_database())"))


def filenode(conn, oid: int) -> int | None:
    row = conn.execute("select pg_catalog.pg_relation_filenode(c.oid) from pg_catalog.pg_class c"
                       " where c.oid = %s", [oid]).fetchone()
    return None if row is None else row[0]


def table_stats(conn, oid: int) -> TableStats:
    row = conn.execute(
        "select pg_catalog.pg_total_relation_size(c.oid), pg_catalog.pg_relation_size(c.oid),"
        " coalesce(pg_catalog.pg_relation_size(nullif(c.reltoastrelid, 0)), 0),"
        " coalesce(s.n_live_tup, 0), c.reltuples, coalesce(ts.n_live_tup, 0), coalesce(t.reltuples, -1),"
        " (select case when pg_catalog.count(*) filter (where st.attname is null) > 0 then null"
        "              else coalesce(pg_catalog.sum(st.avg_width + case a.attalign when 'd' then 7"
        "                   when 'i' then 3 when 's' then 1 else 0 end), 0) end"
        "    from pg_catalog.pg_attribute a"
        "    left join pg_catalog.pg_stats st on st.schemaname = n.nspname and st.tablename = c.relname"
        "         and st.attname = a.attname and not st.inherited"
        "   where a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped),"
        " c.relnatts,"
        " coalesce((select o.option_value::int from pg_catalog.pg_options_to_table(c.reloptions) o"
        "            where o.option_name = 'fillfactor'), 100)"
        "  from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid = c.relnamespace"
        "  left join pg_catalog.pg_class t on t.oid = c.reltoastrelid"
        "  left join pg_catalog.pg_stat_all_tables s on s.relid = c.oid"
        "  left join pg_catalog.pg_stat_all_tables ts on ts.relid = c.reltoastrelid"
        " where c.oid = %s",
        [oid]).fetchone()
    if row is None:
        raise StepFailed("the table is gone")
    total, heap, toast, live, reltuples, tlive, treltuples, width, natts, fillfactor = row
    return TableStats(int(total), int(heap), int(toast), int(live), float(reltuples), int(tlive),
                      float(treltuples), None if width is None else int(width), int(natts), int(fillfactor))


@dataclass(frozen=True)
class Index:
    name: str
    oid: int
    size: int
    usable: bool  # valid, ready and live


def indexes(conn, oid: int) -> list[Index]:
    rows = conn.execute(
        "select ic.relname, ic.oid, pg_catalog.pg_relation_size(ic.oid), i.indisvalid and i.indisready and i.indislive"
        "  from pg_catalog.pg_index i join pg_catalog.pg_class ic on ic.oid = i.indexrelid"
        " where i.indrelid = %s order by 3, 1", [oid]).fetchall()
    return [Index(str(n), int(o), int(s), bool(u)) for n, o, s, u in rows]


def vacuum_sql(name: str, *, full: bool):
    from psycopg import sql

    options = sql.SQL("(full, analyze)" if full else "(analyze)")
    return sql.SQL("vacuum {} {}").format(options, sql.Identifier(SCHEMA, name))


def reindex_sql(index_name: str):
    from psycopg import sql

    return sql.SQL("reindex index {}").format(sql.Identifier(SCHEMA, index_name))


# ---------------------------------------------------------------- the run

class Runner:
    def __init__(self, session: Session, *, limit: int, margin: float, min_gain: int, act: bool, out=print):
        if not MARGIN_MIN <= margin <= MARGIN_MAX:
            raise ToolError(f"the margin must be between {MARGIN_MIN} and {MARGIN_MAX}")
        self.s = session
        self.limit, self.margin, self.min_gain, self.act, self.out = limit, margin, min_gain, act, out
        self.errors = 0

    @property
    def conn(self):
        return self.s.conn

    def _guard(self, label: str, step: str, fn):
        """Run one step of a table: BUSY and ERROR are reported and return None; a lost connection
        or a changed session stops the run."""
        import psycopg

        try:
            return fn()
        except psycopg.errors.LockNotAvailable:
            self.out(f"{label}: BUSY during {step} (a lock was not granted within the lock timeout); skipped")
        except ToolError:
            raise
        except Exception as e:
            if self.s.lost:
                raise ConnectionLost(f"{label}, {step}") from None
            self.errors += 1
            detail = str(e) if isinstance(e, StepFailed) else failure(e)
            self.out(f"{label}: ERROR during {step} ({detail}); skipped")
        return None

    def _estimate(self, oid: int) -> tuple[TableStats, int]:
        stats = table_stats(self.conn, oid)
        return stats, estimate_copy(stats)

    def _index_steps(self, label: str, oid: int) -> bool:
        """Rebuild the table's indexes that fit, smallest first. True when any step is planned."""
        planned = False
        for ix in indexes(self.conn, oid):
            name = f"  index {ix.name}"
            if not ix.usable:
                self.out(f"{name}: invalid or not ready, left out (rebuild or drop it by hand)")
                continue
            database = database_size(self.conn)
            decision = index_decision(ix.size, database, self.limit, self.margin)
            if decision == SKIP:
                self.out(f"{name}: {mb(ix.size)}, SKIP (under {mb(INDEX_MIN)})")
                continue
            self.out(f"{name}: {mb(ix.size)}, room {mb(self.limit - database)}, needs {mb(self.margin * ix.size)}: "
                     + ("REINDEX" if decision == REINDEX else "STOP (left as it is)"))
            if decision != REINDEX:
                continue
            planned = True
            if not self.act:
                continue
            before = filenode(self.conn, ix.oid)
            self.s.maintain(reindex_sql(ix.name), self.out)
            if filenode(self.conn, ix.oid) == before:
                raise StepFailed(f"the index {ix.name} was not rebuilt (its file is unchanged)")
            after = [i for i in indexes(self.conn, oid) if i.oid == ix.oid]
            self.out(f"    rebuilt: {mb(after[0].size if after else 0)} (was {mb(ix.size)})")
        return planned

    def _table(self, label: str, name: str, oid: int) -> str:
        """Index steps, then the gate and the rewrite. Returns the table's decision."""
        planned = self._index_steps(label, oid)
        stats, copy = self._estimate(oid)
        plan = Plan(total=stats.total, copy=copy, database=database_size(self.conn), limit=self.limit,
                    margin=self.margin, min_gain=self.min_gain)
        line = plan.line(label)
        if not self.act:
            doubt = unreliable(stats)
            if doubt:
                line += f" [statistics unreliable: {doubt}]"
            if planned:
                line += " [the rewrite's figures improve after the index steps]"
        self.out(line)
        if plan.decision != REWRITE or not self.act:
            return plan.decision
        before = filenode(self.conn, oid)
        self.s.maintain(vacuum_sql(name, full=True), self.out)
        if filenode(self.conn, oid) == before:
            raise StepFailed("the table was not rewritten (its file is unchanged)")
        after = table_stats(self.conn, oid)
        self.out(f"  rewritten: total {mb(after.total)} (was {mb(plan.total)}),"
                 f" database {mb(database_size(self.conn))}")
        return REWRITE

    def _smallest_first(self, tables: list[tuple[str, int]]) -> list[tuple[str, int, int]]:
        measured = []
        for name, oid in tables:
            label = f"{SCHEMA}.{name}"
            got = self._guard(label, "measuring", lambda oid=oid: self._estimate(oid))
            if got is not None:
                measured.append((got[1], name, oid))
        return [(name, oid, copy) for copy, name, oid in sorted(measured)]

    def _pass(self, tables: list[tuple[str, int]]) -> list[tuple[str, int]]:
        """Take the remaining table with the smallest copy, measured afresh, until none is left.
        Returns the tables the gate stopped."""
        stopped = []
        remaining = list(tables)
        while remaining:
            order = self._smallest_first(remaining)
            if not order:
                break
            name, oid, _ = order[0]
            remaining = [(n, o) for n, o, _ in order[1:]]
            label = f"{SCHEMA}.{name}"
            self.s.check()
            decision = self._guard(label, "the index steps and the rewrite", lambda n=name, o=oid, lb=label:
                                   self._table(lb, n, o))
            if decision == STOP:
                stopped.append((name, oid))
        return stopped

    def run(self, tables: list[tuple[str, int]]) -> int:
        before = database_size(self.conn)
        mode = ("RECLAIM" if self.act
                else "CHECK ONLY (--yes vacuums each table first and decides again on fresh figures)")
        self.out(f"{mode}: limit {mb(self.limit)}, margin {self.margin:.2f}, minimum gain {mb(self.min_gain)},"
                 f" database {mb(before)}")
        try:
            if self.act:
                ready = []
                for name, oid in tables:
                    label = f"{SCHEMA}.{name}"
                    self.s.check()
                    if self._guard(label, "the plain vacuum",
                                   lambda n=name: self.s.maintain(vacuum_sql(n, full=False), self.out) or True):
                        ready.append((name, oid))
                stopped = self._pass(ready)
                if stopped:
                    self.out("second pass over the tables the gate stopped:")
                    self._pass(stopped)
            else:
                for name, oid, _ in self._smallest_first(tables):
                    label = f"{SCHEMA}.{name}"
                    self._guard(label, "planning", lambda n=name, o=oid, lb=label: self._table(lb, n, o))
        except ConnectionLost as e:
            self.out(f"STOPPED: the connection was lost during {e}. A rewrite may still be running on the server:"
                     " wait (up to the 15 min statement timeout), then look with --check before running again.")
            return 1
        except ToolError as e:
            self.out(f"STOPPED: {e}")
            return 1
        after = database_size(self.conn)
        self.out(f"database before {mb(before)}, after {mb(after)}: returned {mb(before - after)}")
        if not self.act:
            self.out("check only: nothing was changed")
        return 1 if self.errors else 0


# ---------------------------------------------------------------- command line

def _number(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a number") from None
    if math.isnan(value) or math.isinf(value):
        raise argparse.ArgumentTypeError("not a finite number")
    return value


def _margin(text: str) -> float:
    value = _number(text)
    if not MARGIN_MIN <= value <= MARGIN_MAX:
        raise argparse.ArgumentTypeError(f"must be between {MARGIN_MIN} and {MARGIN_MAX}")
    return value


def _limit(text: str) -> float:
    value = _number(text)
    if not 0 < value <= MAX_LIMIT_MB:
        raise argparse.ArgumentTypeError(f"must be above 0 and at most {MAX_LIMIT_MB:g}")
    return value


def _not_negative(text: str) -> float:
    value = _number(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="reclaim.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--env-file", required=True, help="env file with SUPABASE_DB_URL and SUPABASE_PROJECT_REF")
    p.add_argument("--local", action="store_true", help="allow only a local database (tests)")
    p.add_argument("--tables", help=f"comma-separated tables of {SCHEMA} (default: the built-in list)")
    p.add_argument("--limit-mb", type=_limit, default=DEFAULT_LIMIT_MB,
                   help=f"database size plus margin x copy must stay under this (default 490,"
                        f" at most {MAX_LIMIT_MB:g})")
    p.add_argument("--margin", type=_margin, default=DEFAULT_MARGIN,
                   help="factor on the estimated copy, 1.0 to 2.0 (default 1.1)")
    p.add_argument("--min-gain-mb", type=_not_negative, default=DEFAULT_MIN_GAIN_MB,
                   help="skip a table that would shrink by less than this (default 1)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="print the plan, change nothing (the default)")
    mode.add_argument("--yes", action="store_true", help="vacuum, rebuild and rewrite what passes the gates")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    secrets: list[str] = []
    try:
        names, explicit = parse_tables(args.tables)
        env = deploylib.load_env(args.env_file)
        secrets = deploylib.secret_values(env)
        deploylib.require(env, "SUPABASE_DB_URL")
        if deploylib.parse_db_url(env["SUPABASE_DB_URL"]).port == TRANSACTION_POOLER_PORT:
            raise ToolError(f"REFUSED: port {TRANSACTION_POOLER_PORT} is the transaction-mode pooler, where session"
                            " settings do not hold; use the session pooler or a direct connection")
        session = Session(deploylib.connect_from_env(env, local=args.local, autocommit=True))
        try:
            session.prepare()
            tables = resolve(session.conn, names, explicit)
            if args.yes:
                running = other_maintenance(session.conn)
                if running:
                    kinds = ", ".join(sorted({kind for kind, _ in running}))
                    raise ToolError(f"REFUSED: another {kinds} is running in this database"
                                    f" (backend {', '.join(str(p) for _, p in running)}); nothing was changed")
            runner = Runner(session, limit=int(args.limit_mb * MB), margin=args.margin,
                            min_gain=int(args.min_gain_mb * MB), act=args.yes)
            return runner.run(tables)
        finally:
            session.conn.close()
    except ToolError as e:
        return deploylib.fail(deploylib.mask(str(e), secrets))
    except Exception as e:  # never a raw message: it can hold parts of the connection string
        return deploylib.fail("failed: " + failure(e))


if __name__ == "__main__":
    sys.exit(main())
