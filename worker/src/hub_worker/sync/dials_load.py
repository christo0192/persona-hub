"""The first load of the dials (`python -m hub_worker --load-dials`): every lead's dials without a
call row, from the retention cutoff on, into `lead_dial`, once. After it the facts runs keep the
dials right window by window (sync.facts), and the lead page lists every dial.

How it runs (the worker is stopped: the caller holds the single-instance lock):
- The cutoff is the start of the IST day HUB_FACTS_DIALS_KEEP_DAYS before today. The leads are
  every lead in the table that is not removed and not erased, sorted by id.
- They are read in chunks of `chunk_leads`: ONE source query per chunk (`dials_load`, the calls
  view read for those leads from the cutoff), then ONE transaction per chunk that writes each of
  those leads' packed row once: their full sorted list of dials without a call row, the newest
  HUB_FACTS_DIALS_MAX_PER_LEAD kept; a lead of the chunk that has a row but no dial left gets
  empty arrays. Rows the keep rule keeps are calls, never written here; one whose call id has no
  call row is counted (`kept_not_stored`: a talked call the facts backfill has not stored).
- Progress is kept in sync_state facts / dials_load in the same transaction: {cutoff,
  chunk_leads, lead_count, lead_set, leads_done, chunks_done, finished, started_at}. It names no
  lead (the Ops page shows sync_state to admins): the resume point is the number of leads done in
  the sorted list, and `lead_count` with `lead_set` (a SHA-256 of the sorted ids) say which list.
  A rerun resumes after the leads done, but only when the leads are the same list: if a lead was
  added, removed or erased since the load started, a resume would skip some, so it refuses and
  asks for `restart`. A finished load is not repeated unless `restart`, which first writes facts /
  dials `loaded` false (the page then shows the stored calls only until the load finishes).
- The last chunk's transaction writes facts / dials {loaded true, kept_from (the cutoff),
  keep_days, loaded_at}: only then does the page list the dials.
- One line per chunk, counts only (no id, name or text).

Memory: about 1 KB of Python per source row, about 250,000 rows for 20,000 leads (about 400 MB a
chunk); `--chunk-leads 10000` halves it for twice the queries.
"""

from __future__ import annotations

import hashlib
import statistics
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol

import psycopg

from hub_worker.db import bookkeeping
from hub_worker.db.connection import DEFAULT_TIMEOUTS, Timeouts, transaction
from hub_worker.sources.facts import CallRow
from hub_worker.sync import dials as dialmod
from hub_worker.sync.facts import _CALL_ID_RE, _person_for, dedupe_calls, stored_owner_lookup
from hub_worker.sync.settings import FactsSettings
from hub_worker.workdays import IST

PROGRESS = "dials_load"
CHUNK_DEFAULT = 20_000
CHUNK_MIN, CHUNK_MAX = 1_000, 50_000


class DialsLoadSource(Protocol):
    def dials_load(self, lead_ids: Sequence[str], cutoff: datetime) -> list[CallRow]: ...


@dataclass
class DialsLoadResult:
    ok: bool
    chunks_run: int = 0
    chunks_total: int = 0
    finished: bool = False
    error: str | None = None


@dataclass(frozen=True)
class Progress:
    """The load's progress row. No lead id: `leads_done` counts the leads written, in the sorted
    list that `lead_count` and `lead_set` identify."""

    cutoff: datetime
    chunk_leads: int
    lead_count: int
    lead_set: str
    leads_done: int = 0
    chunks_done: int = 0
    finished: bool = False
    started_at: str | None = None

    def detail(self) -> dict[str, Any]:
        return {
            "cutoff": self.cutoff.isoformat(),
            "chunk_leads": self.chunk_leads,
            "lead_count": self.lead_count,
            "lead_set": self.lead_set,
            "leads_done": self.leads_done,
            "chunks_done": self.chunks_done,
            "finished": self.finished,
            "started_at": self.started_at,
        }

    @classmethod
    def from_detail(cls, d: dict[str, Any]) -> Progress | None:
        try:
            return cls(
                cutoff=datetime.fromisoformat(d["cutoff"]),
                chunk_leads=int(d["chunk_leads"]),
                lead_count=int(d["lead_count"]),
                lead_set=str(d["lead_set"]),
                leads_done=int(d.get("leads_done") or 0),
                chunks_done=int(d.get("chunks_done") or 0),
                finished=bool(d.get("finished")),
                started_at=d.get("started_at"),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def same_leads(self, ids: Sequence[str]) -> bool:
        return (self.lead_count, self.lead_set) == (len(ids), lead_set_hash(ids))


_LEADS = """
select l.lead_id from worker.lead l
 where l.removed_at is null
   and not exists (select 1 from worker.erasure_suppression s where s.lead_id = l.lead_id)
"""


def lead_ids_to_load(conn: psycopg.Connection) -> list[str]:
    """Every lead not removed and not erased, sorted by id (as Python sorts text)."""
    return sorted(r[0] for r in conn.execute(_LEADS).fetchall())


def lead_set_hash(ids: Sequence[str]) -> str:
    """What identifies the sorted lead list of a load without naming a lead: a SHA-256 of the ids,
    one a line."""
    return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()


def _day(t: datetime) -> str:
    return t.astimezone(IST).date().isoformat()


def _pct(values: Sequence[int], q: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def _bytes_billed(source: Any) -> int:
    take = getattr(source, "query_stats", None)
    if not callable(take):
        return 0
    try:
        stats = take()
    except Exception:
        return 0
    return int(stats.get("bytes_billed", 0)) if isinstance(stats, dict) else 0


def run_dials_load(
    connect: Callable[[], psycopg.Connection],
    source: DialsLoadSource,
    settings: FactsSettings,
    *,
    chunk_leads: int = CHUNK_DEFAULT,
    restart: bool = False,
    now: datetime | None = None,
    timeouts: Timeouts | None = None,
    out: Callable[[str], None] = print,
) -> DialsLoadResult:
    """Run (or resume) the first load. The cutoff and chunk size are those of a new load; an
    unfinished one keeps the ones it started with, and resumes only over the same leads."""
    if not CHUNK_MIN <= chunk_leads <= CHUNK_MAX:
        raise ValueError(f"chunk_leads must be {CHUNK_MIN} to {CHUNK_MAX}")
    write_timeouts = timeouts or Timeouts(
        statement_ms=300_000, lock_ms=30_000, idle_in_transaction_ms=600_000
    )
    with connect() as conn, transaction(conn, DEFAULT_TIMEOUTS):
        db_now = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
        stored = Progress.from_detail(bookkeeping.get_state(conn, dialmod.LANE, PROGRESS).detail)
        ids = lead_ids_to_load(conn)
    now = now or db_now
    if stored is not None and stored.finished and not restart:
        out(f"dials load: already complete from {_day(stored.cutoff)}; use --restart to load again")
        return DialsLoadResult(ok=True, finished=True, chunks_total=stored.chunks_done)
    if stored is not None and not stored.finished and not restart:
        if not stored.same_leads(ids):
            # leads added (or removed, erased) since the start would be skipped or shifted by a
            # resume, while the last chunk still marks every lead loaded: start again instead
            error = (
                f"the leads changed since this load started ({stored.lead_count} then, {len(ids)} now); "
                "run --load-dials --restart"
            )
            out(f"dials load: REFUSED: {error}")
            return DialsLoadResult(ok=False, chunks_total=stored.chunks_done, error=error)
        progress = stored
        out(f"dials load: resuming from {_day(progress.cutoff)}, {progress.chunks_done} chunks done")
    else:
        progress = Progress(
            cutoff=dialmod.retention_cutoff(now, settings.dials_keep_days),
            chunk_leads=chunk_leads,
            lead_count=len(ids),
            lead_set=lead_set_hash(ids),
            started_at=now.isoformat(),
        )
        with connect() as conn, transaction(conn, DEFAULT_TIMEOUTS):
            # the page shows the stored calls only until this load has finished
            if dialmod.state_detail(conn).get("loaded") is not False:
                dialmod.update_state(conn, loaded=False)
            bookkeeping.put_state(conn, dialmod.LANE, PROGRESS, watermark=None, detail=progress.detail())
        out(f"dials load: from {_day(progress.cutoff)} in chunks of {progress.chunk_leads} leads")

    remaining = ids[progress.leads_done :]
    chunks = [remaining[i : i + progress.chunk_leads] for i in range(0, len(remaining), progress.chunk_leads)]
    total = progress.chunks_done + len(chunks)
    result = DialsLoadResult(ok=False, chunks_total=total)
    if not chunks:
        chunks = [[]]  # nothing left to read: the last transaction still marks the load complete
    for n, chunk in enumerate(chunks, start=1):
        last = n == len(chunks)
        number = progress.chunks_done + 1
        started = time.monotonic()
        try:
            rows = source.dials_load(chunk, progress.cutoff) if chunk else []
            billed = _bytes_billed(source)
            with connect() as conn, transaction(conn, write_timeouts):
                counts = _write_chunk(conn, chunk, rows, progress.cutoff, settings, now)
                progress = replace(
                    progress,
                    leads_done=progress.leads_done + len(chunk),
                    chunks_done=number if chunk else progress.chunks_done,
                    finished=last,
                )
                bookkeeping.put_state(conn, dialmod.LANE, PROGRESS, watermark=None, detail=progress.detail())
                if last:
                    dialmod.update_state(
                        conn,
                        loaded=True,
                        kept_from=progress.cutoff.isoformat(),
                        keep_days=settings.dials_keep_days,
                        loaded_at=now.isoformat(),
                    )
        except Exception as exc:
            result.error = bookkeeping.describe_exception(exc)
            out(
                f"dials load: chunk {number} of {total} failed: {result.error}; earlier chunks are kept, "
                "rerun to resume"
            )
            return result
        if chunk:
            result.chunks_run += 1
            out(_chunk_line(number, total, len(chunk), counts, billed, time.monotonic() - started))
    result.ok = result.finished = True
    out(
        f"dials load: complete, {result.chunks_run} chunks run in this process; the page now lists every dial"
    )
    return result


def _write_chunk(
    conn: psycopg.Connection,
    chunk: Sequence[str],
    rows: list[CallRow],
    cutoff: datetime,
    settings: FactsSettings,
    now: datetime,
) -> dict[str, Any]:
    """One chunk in the caller's transaction: each lead of the chunk written once."""
    wanted = set(chunk)
    person_ids = dict(conn.execute("select email, person_id from worker.person").fetchall())
    # advisors resolved as the facts run resolves them: a name two people share is not one person
    owner_of = stored_owner_lookup(conn)
    valid = [
        r
        for r in rows
        if r.started_at is not None and _CALL_ID_RE.fullmatch(r.call_id or "") and r.lead_id in wanted
    ]
    unique, _ = dedupe_calls(valid)
    with_call = dialmod.stored_call_ids(conn, [r.call_id for r in unique], settings.batch_size)
    kept = [r for r in unique if r.kept]
    per_lead: dict[str, list[dialmod.Dial]] = defaultdict(list)
    for r in unique:
        if r.kept or r.call_id in with_call or r.started_at < cutoff:
            continue
        pa = _person_for(r.pa_email, r.pa_name, person_ids, owner_of)
        per_lead[r.lead_id].append(dialmod.make_dial(r.started_at, r.duration_ms, pa))
    stored = dialmod.read_packed(conn, sorted(wanted), settings.batch_size)
    writes: list[tuple[Any, ...]] = []
    written = dropped_cap = 0
    lead_days: set[tuple[str, Any]] = set()
    sizes: list[int] = []
    durations: list[int] = []
    for lead_id in sorted(wanted):
        dials, dropped = dialmod.merge_dials(
            [], per_lead.get(lead_id, []), dialmod.EPOCH, None, settings.dials_max_per_lead
        )
        dropped_cap += dropped
        if dials:
            sizes.append(len(dials))
            lead_days.update((lead_id, d.at.astimezone(IST).date()) for d in dials)
            durations.extend(d.duration_ms for d in dials if d.duration_ms is not None)
        if not dials and lead_id not in stored:
            continue
        if dials == stored.get(lead_id):
            continue
        writes.append(dialmod.packed_row(lead_id, dials, now))
        written += len(dials)
    dialmod.write_packed(conn, writes, settings.batch_size)
    return {
        "rows": len(rows),
        "dials_written": written,
        "leads_written": len(writes),
        "kept": len(kept),
        "kept_not_stored": sum(1 for r in kept if r.call_id not in with_call),
        "lead_days": len(lead_days),
        "sizes": sizes,
        "durations": durations,
        "dropped_cap": dropped_cap,
    }


def _chunk_line(number: int, total: int, leads: int, c: dict[str, Any], billed: int, seconds: float) -> str:
    sizes, durations = c["sizes"], c["durations"]
    median = int(statistics.median(durations)) if durations else 0
    return (
        f"dials load: chunk {number} of {total}: leads {leads}, rows read {c['rows']}, "
        f"dials written {c['dials_written']} (leads {c['leads_written']}, "
        f"dropped by the cap {c['dropped_cap']}), "
        f"kept rows {c['kept']}, kept_not_stored {c['kept_not_stored']}, lead-days {c['lead_days']}, "
        f"dials per lead p50/p90/p99/max {_pct(sizes, 0.5)}/{_pct(sizes, 0.9)}/{_pct(sizes, 0.99)}/"
        f"{max(sizes, default=0)}, duration p50 {median} max {max(durations, default=0)} (source units), "
        f"bytes billed {billed:,}, {seconds:.0f} s"
    )
