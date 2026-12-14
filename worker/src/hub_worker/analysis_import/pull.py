"""`analysis_import pull-leads`: load the leads the import skipped as `missing_lead`, when the source
still has them, through the facts sync itself.

Most skipped leads are still in the source's India lead-id list but outside the facts sync's
working set. The facts sync already loads such leads by a direct lookup when a pending transcript
names them (`to_pull` in `hub_worker.sync.facts`); this command names them for ONE ordinary facts
run instead (`run_facts_sync(..., pull_ids=...)`), so every rule is the sync's own: the same
source, byte caps, filters (erased leads never load; an id must be in that run's India list),
shrink guard, one transaction, a `sync_run` row (lane `facts`), and the single-instance lock.
The run is a full facts run, not a lookup alone, because a `sync_run` row of lane `facts` that
says `ok` is what the app and the worker read as "the facts are fresh".

Which ids: the input's lead ids that are not in `worker.lead` but are in `worker.india_lead_id`
(not erased). Ids in neither have left the source and cannot be pulled; they are counted. With
HUB_RETENTION_MODE=on the stored India list holds only stored leads, so every id not stored and
not erased is named and the run checks its own fresh India list.

Afterwards the pulled leads are leads outside the working set like any other: the next facts run
finds them in the India id list and never marks them missing. Running `analysis_import leads`
again then loads their analysis.

Only counts are printed.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import psycopg

from hub_worker.db.connection import transaction

Out = Callable[[str], None]

# the queries of one ordinary facts run besides the lookups (names as in `planned_queries`)
RUN_QUERIES = ("people", "leads", "calls")
LOOKUP_QUERIES = ("lookup_leads", "lookup_calls")

_STORED = "select lead_id from worker.lead where lead_id = any(%s)"
_INDIA = "select lead_id from worker.india_lead_id where lead_id = any(%s)"
_ERASED = "select lead_id from worker.erasure_suppression where lead_id = any(%s)"


@dataclass(frozen=True)
class PullPlan:
    input_ids: int
    stored: int  # already in worker.lead (whatever their state)
    erased: int  # not stored and under erasure suppression: never loaded
    left_source: int  # not stored and not in the India id list: cannot be pulled
    to_look_up: list[str] = field(default_factory=list)  # not stored, in the India id list
    # retention on: the stored India list holds only stored leads; the run checks its own list
    run_checks_india: bool = False

    def lines(self, prefix: str) -> list[str]:
        if self.run_checks_india:
            return [
                f"{prefix}: {self.input_ids} leads in the input; {self.stored} already in the lead table;"
                f" {len(self.to_look_up)} not loaded (named to the facts run, which looks up those still"
                f" in its India lead-id list); {self.erased} erased (never loaded)"
            ]
        return [
            f"{prefix}: {self.input_ids} leads in the input; {self.stored} already in the lead table;"
            f" {len(self.to_look_up)} not loaded and still in the India lead-id list (to look up);"
            f" {self.left_source} not loaded and not in that list (cannot be pulled);"
            f" {self.erased} erased (never loaded)"
        ]


def plan(conn: psycopg.Connection, input_ids: Iterable[str], *, india_list_complete: bool = True) -> PullPlan:
    """Read-only: which of the input's leads to look up.

    `india_list_complete` False (retention on: the facts sync stores India ids only for stored
    leads): the stored India list cannot tell which ids left the source, so every id not stored
    and not erased is named; the run itself keeps only those in its fresh India list, exactly as
    for a pending transcript, so an id that left the source costs no lookup."""
    ids = sorted({i for i in input_ids if i})
    with transaction(conn):
        stored = {r[0] for r in conn.execute(_STORED, [ids]).fetchall()}
        india = {r[0] for r in conn.execute(_INDIA, [ids]).fetchall()}
        erased = {r[0] for r in conn.execute(_ERASED, [ids]).fetchall()}
    missing = [i for i in ids if i not in stored]
    if not india_list_complete:
        india = set(missing)
    return PullPlan(
        input_ids=len(ids),
        stored=len(stored),
        erased=sum(1 for i in missing if i in erased),
        left_source=sum(1 for i in missing if i not in india and i not in erased),
        to_look_up=[i for i in missing if i in india and i not in erased],
        run_checks_india=not india_list_complete,
    )


def dry_run(source: Any, n_ids: int, out: Out) -> int:
    """The bytes the two lookup queries would scan for `n_ids` ids, and those of the ordinary facts
    run they ride on, from BigQuery dry runs. Nothing that reads data runs. Returns an exit code."""
    planned = getattr(source, "planned_queries", None)
    runner = getattr(source, "runner", None)
    if not callable(planned) or runner is None:
        out("pull-leads dry run: this facts source cannot report a dry run")
        return 2
    from hub_worker.sources.bigquery_facts import ID_CHUNK

    chunks = max(1, math.ceil(n_ids / ID_CHUNK)) if n_ids else 0
    per: dict[str, int] = {}
    for name, sql, params in planned():
        if name not in LOOKUP_QUERIES and name not in RUN_QUERIES and not name.startswith("activity_"):
            continue
        try:
            per[name] = int(runner.dry_run(name, sql, params))
        except Exception as e:  # a refused dry run (over a cap) is a finding, not a crash
            out(f"pull-leads dry run: {name} FAILED: {e}")
            return 1
    lookups = sum(per.get(n, 0) for n in LOOKUP_QUERIES) * chunks
    run = sum(v for k, v in per.items() if k not in LOOKUP_QUERIES)
    for n in LOOKUP_QUERIES:
        out(f"pull-leads dry run: {n}: {per.get(n, 0):,} bytes per query, {chunks} queries")
    out(f"pull-leads dry run: the two lookup queries would scan {lookups:,} bytes")
    others = ", ".join(f"{k} {v:,}" for k, v in sorted(per.items()) if k not in LOOKUP_QUERIES)
    out(f"pull-leads dry run: the ordinary facts run they ride on: {others} ({run:,} bytes)")
    total = lookups + run
    cap = getattr(runner, "max_bytes_total", None)
    against = f" against the process cap of {cap:,}" if isinstance(cap, int) else ""
    out(f"pull-leads dry run: estimated scan {total:,} bytes ({total / 1e9:.2f} GB){against}; nothing run")
    return 0


def stored_now(conn: psycopg.Connection, ids: list[str]) -> int:
    with transaction(conn):
        return len(conn.execute(_STORED, [ids]).fetchall())


def report_lines(run_id: int, counts: Mapping[str, int], asked: int, now_stored: int) -> list[str]:
    def written(p: str) -> int:
        return counts.get(f"{p}_inserted", 0) + counts.get(f"{p}_updated", 0)

    return [
        f"pull-leads: facts run {run_id} ok; {asked} asked, {counts.get('leads_pull_looked_up', 0)}"
        f" looked up, {counts.get('leads_pull_found', 0)} found and stored",
        f"pull-leads: the run wrote {written('leads')} lead rows and {written('calls')} call rows in all"
        " (the ordinary run's included)",
        f"pull-leads: {now_stored} of the {asked} are in the lead table now;"
        " run `analysis_import leads` again to load their analysis",
    ]
