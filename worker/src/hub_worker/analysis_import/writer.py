"""Writing the per-lead rows through the `worker.*` views as role `hub_worker`, in batches of leads,
one transaction per batch, with keyed upserts that write only rows that differ.

Which leads are written (checked inside each batch's transaction, rows locked first):
  - a lead must already exist in `private.lead` (the facts sync loads it); one that does not is
    counted (`missing_lead`) and skipped, never created;
  - a lead the facts sync removed (`removed_at`) or an erased lead (`erasure_suppression`) is
    counted and skipped;
  - **a lead with results from the live pipeline is never overwritten** (`newer_live_result`). The
    rule, from the tables' stamps: the lead has a `call_analysis` row (only the live job writes
    those), or a `lead_insight` row whose (model, prompt_version) is not this import's stamp, or a
    `lead_persona` row or any `lead_item` whose method is not this import's method. Every live
    write stamps all of these, so any one of them marks the lead as the live pipeline's.
For a lead it may write, it removes its own earlier rows that are no longer in the input (items
with its method, exchanges of those items), then upserts items, exchanges, persona and card. An
item or exchange that names a call with no row in `worker.call` (made before the facts window, or
a dial the facts sync did not keep) is written as it is, with the call time it carries, and
counted in `WriteReport.calls_not_stored`; it never fails a batch and never changes the
reconciliation, which counts persona placements, not calls. Running
it again writes nothing; a batch that fails rolls back alone, so a rerun resumes where it stopped.

`persona_stat` for the as-of day carries the APPROVED figures: it is computed from the input
placements, which the importer reconciles with the approved totals before writing anything, not
from the rows that could be loaded (a skipped lead must not lower a figure the owner approved).
Beside them, `loaded` and `provisional_loaded` count how many of those leads are in the lead
list now, so the app can say what is missing.

Statements are constants; values are parameters only.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from hub_worker.analysis_import.config import Stamp
from hub_worker.analysis_import.mapping import SOURCE, LeadRows, Placed
from hub_worker.db.connection import transaction
from hub_worker.persona import PROV

_LEADS = "select lead_id, removed_at is not null from worker.lead where lead_id = any(%s)"
_ERASED = "select lead_id from worker.erasure_suppression where lead_id = any(%s)"
_INSIGHT = (
    "select lead_id, model, prompt_version from worker.lead_insight where lead_id = any(%s)"
    " order by lead_id for update"
)
_PERSONA = (
    "select lead_id, method from worker.lead_persona where lead_id = any(%s) order by lead_id for update"
)
_OTHER_ITEMS = "select distinct lead_id from worker.lead_item where lead_id = any(%s) and method <> %s"
_ANALYSED = "select distinct lead_id from worker.call_analysis where lead_id = any(%s)"
_STORED_CALLS = "select call_id from worker.call where call_id = any(%s)"

_DELETE_EXCHANGES = """
delete from worker.objection_exchange x
 where x.lead_id = any(%s) and not (x.exchange_id = any(%s))
   and exists (select 1 from worker.lead_item i where i.item_id = x.exchange_id and i.method = %s)
"""
_DELETE_ITEMS = (
    "delete from worker.lead_item where lead_id = any(%s) and method = %s and not (item_id = any(%s))"
)

_UPSERT_ITEM = """
insert into worker.lead_item as t
       (item_id, lead_id, call_id, call_started_at, kind, category, quote, minute, is_primary, method,
        provisional, what, source, detail)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (item_id) do update
   set lead_id = excluded.lead_id, call_id = excluded.call_id, call_started_at = excluded.call_started_at,
       kind = excluded.kind, category = excluded.category, quote = excluded.quote, minute = excluded.minute,
       is_primary = excluded.is_primary, method = excluded.method, provisional = excluded.provisional,
       what = excluded.what, source = excluded.source, detail = excluded.detail
 where t.method = excluded.method
   and (t.lead_id, t.call_id, t.call_started_at, t.kind, t.category, t.quote, t.minute, t.is_primary,
        t.provisional, t.what, t.source, t.detail)
       is distinct from
       (excluded.lead_id, excluded.call_id, excluded.call_started_at, excluded.kind, excluded.category,
        excluded.quote, excluded.minute, excluded.is_primary, excluded.provisional, excluded.what,
        excluded.source, excluded.detail)
"""

_UPSERT_EXCHANGE = """
insert into worker.objection_exchange as t
       (exchange_id, lead_id, call_id, persona_code, objection_theme, lead_quote, advisor_reply_summary,
        advisor_turn, outcome, approach_code, before_sale, lead_enrolled)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (exchange_id) do update
   set lead_id = excluded.lead_id, call_id = excluded.call_id, persona_code = excluded.persona_code,
       objection_theme = excluded.objection_theme, lead_quote = excluded.lead_quote,
       advisor_reply_summary = excluded.advisor_reply_summary, advisor_turn = excluded.advisor_turn,
       outcome = excluded.outcome, approach_code = excluded.approach_code, before_sale = excluded.before_sale,
       lead_enrolled = excluded.lead_enrolled
 where (t.lead_id, t.call_id, t.persona_code, t.objection_theme, t.lead_quote, t.advisor_reply_summary,
        t.advisor_turn, t.outcome, t.approach_code, t.before_sale, t.lead_enrolled)
       is distinct from
       (excluded.lead_id, excluded.call_id, excluded.persona_code, excluded.objection_theme,
        excluded.lead_quote, excluded.advisor_reply_summary, excluded.advisor_turn, excluded.outcome,
        excluded.approach_code, excluded.before_sale, excluded.lead_enrolled)
"""

_UPSERT_PERSONA = """
insert into worker.lead_persona as t
       (lead_id, persona_code, persona_suggested, placement, qualified_at, method, rules_version, changed_at)
values (%s, %s, %s, %s, %s, %s, %s, %s)
on conflict (lead_id) do update
   set persona_code = excluded.persona_code, persona_suggested = excluded.persona_suggested,
       placement = excluded.placement, qualified_at = excluded.qualified_at, method = excluded.method,
       rules_version = excluded.rules_version, changed_at = excluded.changed_at
 where t.method = excluded.method
   and (t.persona_code, t.persona_suggested, t.placement, t.qualified_at, t.rules_version, t.changed_at)
       is distinct from
       (excluded.persona_code, excluded.persona_suggested, excluded.placement, excluded.qualified_at,
        excluded.rules_version, excluded.changed_at)
"""

_UPSERT_INSIGHT = """
insert into worker.lead_insight as t
       (lead_id, card, placement, model, prompt_version, taxonomy_version, rules_version, source_calls,
        analysed_through, analysed_at)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (lead_id) do update
   set card = excluded.card, placement = excluded.placement, model = excluded.model,
       prompt_version = excluded.prompt_version, taxonomy_version = excluded.taxonomy_version,
       rules_version = excluded.rules_version, source_calls = excluded.source_calls,
       analysed_through = excluded.analysed_through, analysed_at = excluded.analysed_at
 where t.model = excluded.model and t.prompt_version = excluded.prompt_version
   and (t.card, t.placement, t.taxonomy_version, t.rules_version, t.source_calls, t.analysed_through,
        t.analysed_at)
       is distinct from
       (excluded.card, excluded.placement, excluded.taxonomy_version, excluded.rules_version,
        excluded.source_calls, excluded.analysed_through, excluded.analysed_at)
"""

# the import's own persona rows, for the re-count after writing
_LOADED = """
select p.lead_id, p.persona_code, p.persona_suggested,
       coalesce((p.placement #>> '{earlier_run,enrolled}')::boolean, false)
  from worker.lead_persona p
 where p.method = %s and p.placement ->> 'source' = %s
"""
_PERSONAS = "select pid from worker.persona"
# the input's leads that are in the lead list now: stored, not removed, not erased
_IN_LEAD_LIST = """
select l.lead_id from worker.lead l
 where l.lead_id = any(%s) and l.removed_at is null
   and not exists (select 1 from worker.erasure_suppression e where e.lead_id = l.lead_id)
"""
_STATS_OF_DAY = "select pid, stats from worker.persona_stat where as_of = %s"
_UPSERT_STAT = """
insert into worker.persona_stat as t (pid, as_of, stats) values (%s, %s, %s)
on conflict (pid, as_of) do update set stats = excluded.stats where t.stats is distinct from excluded.stats
"""


class BatchFailed(RuntimeError):
    """A batch could not be written; it was rolled back. The message names the batch, not a lead."""


@dataclass
class WriteReport:
    leads_written: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    rows: Counter[str] = field(default_factory=Counter)  # rows inserted or changed, by table
    unchanged: Counter[str] = field(default_factory=Counter)  # rows already as they should be
    deleted: Counter[str] = field(default_factory=Counter)  # the import's own rows no longer in the input
    # rows written that name a call not stored in worker.call, by table (counted, never refused)
    calls_not_stored: Counter[str] = field(default_factory=Counter)
    loaded_ids: set[str] = field(default_factory=set)  # leads whose rows are now the import's
    batches: int = 0


def classify(conn: psycopg.Connection, lead_ids: Sequence[str], stamp: Stamp) -> dict[str, str]:
    """Lead id -> skip reason, for the leads of `lead_ids` that may not be written. Call inside a
    transaction: it locks the leads' insight and persona rows."""
    ids = list(lead_ids)
    present = dict(conn.execute(_LEADS, [ids]).fetchall())
    erased = {r[0] for r in conn.execute(_ERASED, [ids]).fetchall()}
    live: set[str] = set()
    for lead_id, model, prompt in conn.execute(_INSIGHT, [ids]).fetchall():
        if (model, prompt) != (stamp.model, stamp.prompt_version):
            live.add(lead_id)
    live |= {r[0] for r in conn.execute(_PERSONA, [ids]).fetchall() if r[1] != stamp.method}
    live |= {r[0] for r in conn.execute(_OTHER_ITEMS, [ids, stamp.method]).fetchall()}
    live |= {r[0] for r in conn.execute(_ANALYSED, [ids]).fetchall()}
    out: dict[str, str] = {}
    for lead_id in ids:
        if lead_id not in present:
            out[lead_id] = "missing_lead"
        elif lead_id in erased:
            out[lead_id] = "erased_lead"
        elif present[lead_id]:
            out[lead_id] = "removed_lead"
        elif lead_id in live:
            out[lead_id] = "newer_live_result"
    return out


def _many(cur: psycopg.Cursor[Any], sql: str, rows: list[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    cur.executemany(sql, rows)
    return max(cur.rowcount, 0)


def write_batch(
    conn: psycopg.Connection, batch: Sequence[LeadRows], stamp: Stamp, report: WriteReport
) -> None:
    """One transaction: check, clear stale rows of the import, upsert."""
    with transaction(conn), conn.cursor() as cur:
        skip = classify(conn, [r.lead_id for r in batch], stamp)
        report.skipped.update(skip.values())
        todo = [r for r in batch if r.lead_id not in skip]
        if not todo:
            return
        ids = [r.lead_id for r in todo]
        items = [it for r in todo for it in r.items]
        exchanges = [x for r in todo for x in r.exchanges]
        report.deleted["objection_exchange"] += cur.execute(
            _DELETE_EXCHANGES, [ids, [x.exchange_id for x in exchanges], stamp.method]
        ).rowcount
        report.deleted["lead_item"] += cur.execute(
            _DELETE_ITEMS, [ids, stamp.method, [it.item_id for it in items]]
        ).rowcount
        # rows that name a call with no row in worker.call (a call outside the facts window, or an
        # unanswered dial that was not kept): written as they are, with the call time they carry,
        # and counted; the lead page lists them without a call number
        refs = sorted({i.call_id for i in items if i.call_id} | {x.call_id for x in exchanges if x.call_id})
        stored = {r[0] for r in conn.execute(_STORED_CALLS, [refs]).fetchall()} if refs else set()
        not_stored = {
            "lead_item": sum(1 for it in items if it.call_id and it.call_id not in stored),
            "objection_exchange": sum(1 for x in exchanges if x.call_id and x.call_id not in stored),
        }
        counts = {
            "lead_item": (len(items), _many(cur, _UPSERT_ITEM, [
                (r.item_id, r.lead_id, r.call_id, r.call_started_at, r.kind, r.category, r.quote, r.minute,
                 r.is_primary, r.method, r.provisional, r.what, r.source, Jsonb(r.detail)) for r in items])),
            "objection_exchange": (len(exchanges), _many(cur, _UPSERT_EXCHANGE, [
                (x.exchange_id, x.lead_id, x.call_id, x.persona_code, x.objection_theme, x.lead_quote,
                 x.advisor_reply_summary, x.advisor_turn, x.outcome, x.approach_code, x.before_sale,
                 x.lead_enrolled) for x in exchanges])),
            "lead_persona": (len(todo), _many(cur, _UPSERT_PERSONA, [
                (p.lead_id, p.persona_code, p.persona_suggested, Jsonb(p.placement), p.qualified_at, p.method,
                 p.rules_version, p.changed_at) for p in (r.persona for r in todo)])),
            "lead_insight": (len(todo), _many(cur, _UPSERT_INSIGHT, [
                (i.lead_id, Jsonb(i.card), Jsonb(i.placement), i.model, i.prompt_version, i.taxonomy_version,
                 i.rules_version, list(i.source_calls), i.analysed_through, i.analysed_at)
                for i in (r.insight for r in todo)])),
        }  # fmt: skip
    for table, (total, written) in counts.items():
        report.rows[table] += written
        report.unchanged[table] += total - written
    report.calls_not_stored.update(not_stored)
    report.leads_written += len(todo)
    report.loaded_ids.update(ids)


def write_all(
    conn: psycopg.Connection,
    rows: Iterable[LeadRows],
    stamp: Stamp,
    *,
    batch_size: int = 200,
    progress: Callable[[int, WriteReport], None] | None = None,
) -> WriteReport:
    report = WriteReport()
    batch: list[LeadRows] = []

    def flush() -> None:
        report.batches += 1
        try:
            write_batch(conn, batch, stamp, report)
        except psycopg.Error as e:
            raise BatchFailed(
                f"batch {report.batches} failed and was rolled back ({type(e).__name__}"
                f"{', SQLSTATE ' + e.sqlstate if e.sqlstate else ''});"
                " earlier batches are kept, run again to resume"
            ) from None
        if progress is not None:
            progress(report.batches, report)
        batch.clear()

    for r in rows:
        batch.append(r)
        if len(batch) >= batch_size:
            flush()
    if batch:
        flush()
    return report


def loaded_placements(
    conn: psycopg.Connection, stamp: Stamp, lead_ids: set[str] | None = None
) -> list[Placed]:
    """The import's own persona rows as the reconciliation counts them (all, or only `lead_ids`)."""
    with transaction(conn):
        rows = conn.execute(_LOADED, [stamp.method, SOURCE]).fetchall()
    return [Placed(code, suggested, bool(enr)) for lead_id, code, suggested, enr in rows
            if lead_ids is None or lead_id in lead_ids]  # fmt: skip


def personas_in_database(conn: psycopg.Connection) -> set[str]:
    with transaction(conn):
        return {r[0] for r in conn.execute(_PERSONAS).fetchall()}


def approved_stats(
    placed: Mapping[str, Placed], pids: Iterable[str], in_list: set[str], method: str
) -> dict[str, dict[str, Any]]:
    """The `persona_stat` object per persona from the INPUT placements (lead id -> placement),
    which the importer has reconciled with the approved totals before writing anything: `leads`,
    `enrolled` and `provisional` are the approved figures, whatever could be loaded. `loaded` and
    `provisional_loaded` say how many of those leads are in the lead list now (`in_list`: stored,
    not removed, not erased). Pure, for the tests."""
    out: dict[str, dict[str, Any]] = {}
    for pid in pids:
        mine = [i for i, p in placed.items() if p.code == pid]
        prov = [i for i, p in placed.items() if p.code == PROV and p.suggested == pid]
        out[pid] = {
            "leads": len(mine),
            "enrolled": sum(1 for i in mine if placed[i].enrolled),
            "provisional": len(prov),
            "loaded": sum(1 for i in mine if i in in_list),
            "provisional_loaded": sum(1 for i in prov if i in in_list),
            "source": SOURCE,
            "method": method,
        }
    return out


@dataclass(frozen=True)
class StatLine:
    """One persona's row as written, for the printed table (counts only)."""

    pid: str
    stats: dict[str, Any]
    before: dict[str, Any] | None  # the row of the as-of day before this run, if any
    written: bool  # inserted or changed

    @property
    def state(self) -> str:
        if not self.written:
            return "unchanged"
        if self.before is None:
            return "new"
        was = self.before.get("leads")
        return "changed" if was == self.stats["leads"] else f"changed (leads was {was})"


def write_persona_stats(
    conn: psycopg.Connection, stamp: Stamp, placed: Mapping[str, Placed]
) -> list[StatLine]:
    """`app.persona_stat` for the as-of day, one row per persona in the database, from the input
    placements (`approved_stats`), never from the rows that happened to load. The upsert updates
    a row that differs (a run on a database holding other figures corrects them) and leaves an
    equal row alone (a rerun changes nothing)."""
    with transaction(conn), conn.cursor() as cur:
        pids = sorted(r[0] for r in conn.execute(_PERSONAS).fetchall())
        in_list = {r[0] for r in conn.execute(_IN_LEAD_LIST, [list(placed)]).fetchall()}
        before = dict(conn.execute(_STATS_OF_DAY, [stamp.as_of]).fetchall())
        stats = approved_stats(placed, pids, in_list, stamp.method)
        lines = []
        for pid in pids:
            cur.execute(_UPSERT_STAT, [pid, stamp.as_of, Jsonb(stats[pid])])
            lines.append(StatLine(pid, stats[pid], before.get(pid), cur.rowcount > 0))
    return lines
