"""Reading the baseline and the facts a shadow read needs, through the worker's views (read only).

The baseline is the earlier, owner-approved whole-lead analysis as the import stored it
(`analysis_import`): a `lead_persona` row with its `method` stamp and `placement.source =
'earlier_run'`, the lead card's `source_calls` (the calls that read covered), and items with
call references and objection outcomes. Only leads that are not removed or erased, and that
have at least one of those calls loaded in `worker.call`, are candidates.

Transcript keys come from what the poller recorded (`transcript_seen`, the call's current
transcript first). Calls the poller never saw (the baseline is older than the poller's window)
are looked up once through the transcript source's `detect` (small columns only, never the text)
from the earliest such call's start minus a margin, and the newest completed transcript of the
same lead is taken, as the poller would.

Every statement is a constant; values are parameters only. Nothing here writes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

from hub_worker.analysis_import.config import CONFIG_FILE, ImportConfigError, load_config
from hub_worker.analysis_import.mapping import SOURCE as EARLIER_RUN
from hub_worker.captions.ids import rank as caption_rank
from hub_worker.db.connection import transaction
from hub_worker.db.results import load_lead_state
from hub_worker.sources.transcripts import TranscriptKey, TranscriptSource

CHUNK = 1000
DETECT_MARGIN = timedelta(days=2)
FETCH_MARGIN = timedelta(days=2)

_CANDIDATES = """
select p.lead_id, p.persona_code, p.persona_suggested, p.placement, i.source_calls
  from worker.lead_persona p
  join worker.lead l on l.lead_id = p.lead_id and l.removed_at is null
  left join worker.lead_insight i on i.lead_id = p.lead_id
 where p.method = %s and p.placement ->> 'source' = %s
   and not exists (select 1 from worker.erasure_suppression e where e.lead_id = p.lead_id)
 order by p.lead_id
"""

_LOADED_CALLS = """
select c.lead_id, c.call_id from worker.call c where c.lead_id = any(%s)
"""

_ITEMS = """
select i.lead_id, i.item_id, i.call_id, i.kind, i.category, i.source, i.is_primary, i.minute,
       coalesce(i.detail ->> 'outcome', x.outcome)
  from worker.lead_item i
  left join worker.objection_exchange x on x.exchange_id = i.item_id
 where i.lead_id = any(%s) and i.method = %s
 order by i.lead_id, i.item_id
"""

_CALLS = """
select c.call_id, c.started_at, c.duration_ms, c.call_no, c.transcript_id
  from worker.call c
 where c.lead_id = %s and c.call_id = any(%s)
 order by c.started_at, c.call_id
"""

# the call's current transcript when the poller recorded it, else the newest seen one of the call
_SEEN_KEYS = """
select distinct on (s.call_id) s.call_id, s.transcript_id, s.hubspot_id, s.source_call_at
  from worker.transcript_seen s
  join worker.call c on c.call_id = s.call_id
 where s.call_id = any(%s) and s.hubspot_id is not null
   and coalesce(s.transcript_status, 'completed') = 'completed'
 order by s.call_id, (s.transcript_id = c.transcript_id) desc, s.processing_timestamp desc nulls last,
          s.transcript_id desc
"""


@dataclass(frozen=True)
class BaselineLead:
    lead_id: str
    code: str
    suggested: str | None
    how: str | None
    anchor: str | None
    source_calls: tuple[str, ...]  # the calls the stored read covered
    loaded_calls: tuple[str, ...]  # those of them that are in worker.call


@dataclass(frozen=True)
class PlannedCall:
    call_id: str
    started_at: datetime
    duration_ms: int | None
    call_no: int | None
    transcript_id: str | None  # the call's current transcript in worker.call, if any


@dataclass(frozen=True)
class LeadPlan:
    lead_id: str
    calls: tuple[PlannedCall, ...]  # in start order
    laid_off: bool
    qualified_at: datetime | None
    sale_date: date | None


def default_method(private_dir: Path) -> str | None:
    """The baseline's method stamp from the import's private configuration, when it is there."""
    path = Path(private_dir) / CONFIG_FILE
    if not path.is_file():
        return None
    try:
        return load_config(path).stamp.method
    except ImportConfigError:
        return None


def _chunks(values: Sequence[str]) -> Iterable[list[str]]:
    for i in range(0, len(values), CHUNK):
        yield list(values[i : i + CHUNK])


def read_candidates(conn: psycopg.Connection, method: str) -> list[BaselineLead]:
    with transaction(conn):
        rows = conn.execute(_CANDIDATES, [method, EARLIER_RUN]).fetchall()
    loaded: dict[str, set[str]] = {}
    ids = [r[0] for r in rows]
    for chunk in _chunks(ids):
        with transaction(conn):
            for lead_id, call_id in conn.execute(_LOADED_CALLS, [chunk]).fetchall():
                loaded.setdefault(lead_id, set()).add(call_id)
    out = []
    for lead_id, code, suggested, placement, source_calls in rows:
        placement = placement if isinstance(placement, Mapping) else {}
        anchor = placement.get("anchor")
        calls = tuple(source_calls or ())
        have = loaded.get(lead_id, set())
        out.append(
            BaselineLead(
                lead_id=lead_id,
                code=code,
                suggested=suggested,
                how=placement.get("how") if isinstance(placement.get("how"), str) else None,
                anchor=anchor.get("category") if isinstance(anchor, Mapping) else None,
                source_calls=calls,
                loaded_calls=tuple(c for c in calls if c in have),
            )
        )
    return out


def snapshot(conn: psycopg.Connection, method: str, leads: Sequence[BaselineLead]) -> dict[str, Any]:
    """The stored read of `leads`, codes only (no quote or text): placement, the calls it covered
    and every item's call, kind, category, whose words, primary flag, minute and outcome."""
    by_id: dict[str, dict[str, Any]] = {
        b.lead_id: {
            "code": b.code,
            "suggested": b.suggested,
            "how": b.how,
            "anchor": b.anchor,
            "calls": list(b.source_calls),
            "loaded_calls": list(b.loaded_calls),
            "items": [],
        }
        for b in leads
    }
    for chunk in _chunks(list(by_id)):
        with transaction(conn):
            rows = conn.execute(_ITEMS, [chunk, method]).fetchall()
        for lead_id, item_id, call_id, kind, category, source, primary, minute, outcome in rows:
            by_id[lead_id]["items"].append(
                {
                    "item_id": item_id,
                    "call_id": call_id,
                    "kind": kind,
                    "category": category,
                    "source": source,
                    "primary": bool(primary),
                    "minute": None if minute is None else float(minute),
                    "outcome": outcome,
                }
            )
    return {"method": method, "leads": by_id}


def lead_plan(
    conn: psycopg.Connection, lead_id: str, call_ids: Sequence[str], *, qualify_ms: int = 300_000
) -> LeadPlan:
    """The calls to read (those of `call_ids` loaded in worker.call, in start order) and the lead
    facts the pipeline uses. The facts come from production's own loader."""
    state = load_lead_state(conn, lead_id, qualify_ms=qualify_ms)
    with transaction(conn):
        rows = conn.execute(_CALLS, [lead_id, list(call_ids)]).fetchall()
    calls = tuple(PlannedCall(r[0], r[1], None if r[2] is None else int(r[2]), r[3], r[4]) for r in rows)
    return LeadPlan(lead_id, calls, state.laid_off, state.qualified_at, state.sale_date)


def seen_keys(conn: psycopg.Connection, call_ids: Sequence[str]) -> dict[str, TranscriptKey]:
    out: dict[str, TranscriptKey] = {}
    for chunk in _chunks(list(call_ids)):
        with transaction(conn):
            for call_id, transcript_id, hubspot_id, source_call_at in conn.execute(
                _SEEN_KEYS, [chunk]
            ).fetchall():
                out[call_id] = TranscriptKey(call_id, transcript_id, hubspot_id, source_call_at)
    return out


def detect_keys(
    source: TranscriptSource, wanted: Mapping[str, tuple[str, datetime]]
) -> dict[str, TranscriptKey]:
    """Keys of the calls in `wanted` (call id -> (lead id, call start)) through one `detect` call:
    the current completed transcript of that call whose lead is the call's lead, ranked as the
    poller ranks them (`captions.ids.rank`: a real id beats a caption, then the newest)."""
    if not wanted:
        return {}
    start = min(at for _, at in wanted.values()) - DETECT_MARGIN
    best: dict[str, tuple[tuple[Any, ...], TranscriptKey]] = {}
    for row in source.detect(call_window_start=start, processed_after=None):
        want = wanted.get(row.call_id)
        if want is None or row.hubspot_id != want[0] or row.status not in (None, "completed"):
            continue
        rank = caption_rank(row.transcript_id, row.processing_timestamp)
        if row.call_id not in best or rank > best[row.call_id][0]:
            key = TranscriptKey(row.call_id, row.transcript_id, row.hubspot_id, row.source_call_at)
            best[row.call_id] = (rank, key)
    return {cid: key for cid, (_, key) in best.items()}


def fetch_window(keys: Sequence[TranscriptKey], starts: Mapping[str, datetime]) -> datetime:
    """The lower partition bound for fetching `keys`: the earliest source call time (or the call's
    own start where the source time is unknown) minus a margin."""
    times = [k.source_call_at or starts[k.call_id] for k in keys]
    return min(times) - FETCH_MARGIN


def key_record(key: TranscriptKey) -> dict[str, Any]:
    return {
        "transcript_id": key.transcript_id,
        "hubspot_id": key.hubspot_id,
        "source_call_at": None if key.source_call_at is None else key.source_call_at.isoformat(),
    }


def key_from_record(call_id: str, rec: Mapping[str, Any]) -> TranscriptKey:
    at = rec.get("source_call_at")
    return TranscriptKey(
        call_id, str(rec["transcript_id"]), str(rec["hubspot_id"]), datetime.fromisoformat(at) if at else None
    )
