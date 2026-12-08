"""The lead's dials that have no call row (`lead_dial`), shared by the facts run (sync.facts) and
the one-shot first load (sync.dials_load), with HUB_FACTS_DIALS=on.

A lead's dials are ONE packed row: three parallel arrays (time, duration in ms, advisor person
id), oldest first. No call id is stored, so a run cannot update a dial in place: it REPLACES the
slice of a lead's dials that falls in the time window it just read with what the source returned
for that window (`merge_dials`). What lies outside the window is kept as it was. A dial that has a
call row is never a dial here (the caller drops call ids found in `worker.call`).

Pure helpers here (unit tested without a database) and the SQL both writers use.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from hub_worker.db import bookkeeping
from hub_worker.workdays import IST

LANE = "facts"
STATE = "dials"  # sync_state facts / dials: {loaded, kept_from, keep_days, loaded_at}
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# lead_dial stores durations and person ids as integer (4 bytes); private.person ids are bigint
INT32_MAX = 2_147_483_647


class PersonIdTooLarge(ValueError):
    """An advisor person id above the integer range of lead_dial: the run fails and says so."""


@dataclass(frozen=True)
class Dial:
    at: datetime
    duration_ms: int | None = None
    pa: int | None = None


def dial_key(d: Dial) -> tuple[datetime, int, int]:
    """The stored order: time, then duration, then advisor (unknown values first)."""
    return (d.at, -1 if d.duration_ms is None else d.duration_ms, -1 if d.pa is None else d.pa)


def make_dial(at: datetime, duration_ms: int | None, pa: int | None) -> Dial:
    """A dial fit for the table: a negative or out-of-range duration is unknown; a person id above
    the integer range refuses the run."""
    if pa is not None and pa > INT32_MAX:
        raise PersonIdTooLarge("an advisor person id is above the integer range of lead_dial; run refused")
    if duration_ms is not None and not 0 <= duration_ms <= INT32_MAX:
        duration_ms = None
    return Dial(at, duration_ms, pa)


def retention_cutoff(now: datetime, keep_days: int) -> datetime:
    """The start of the IST day `keep_days` before today (the same instant worker.prune_dials
    computes)."""
    day = now.astimezone(IST).date() - timedelta(days=keep_days)
    return datetime(day.year, day.month, day.day, tzinfo=IST)


def in_window(at: datetime, lo: datetime, hi: datetime | None) -> bool:
    return at >= lo and (hi is None or at < hi)


def merge_dials(
    stored: Sequence[Dial], window_dials: Iterable[Dial], lo: datetime, hi: datetime | None, cap: int
) -> tuple[list[Dial], int]:
    """The lead's new list: the stored dials outside [lo, hi) and the dials the source returned
    for that window, in the stored order (`dial_key`, a stable order on ties), the newest `cap`
    kept. Returns (dials, how many the cap dropped)."""
    merged = sorted([d for d in stored if not in_window(d.at, lo, hi)] + list(window_dials), key=dial_key)
    dropped = max(0, len(merged) - cap)
    return merged[dropped:], dropped


def add_missing(stored: Sequence[Dial], window_dials: Iterable[Dial], cap: int) -> tuple[list[Dial], int]:
    """Insert-only (the window guard held): every stored dial stays; a source dial is added when no
    stored dial has the same time and the same advisor."""
    present = {(d.at, d.pa) for d in stored}
    merged = sorted([*stored, *(d for d in window_dials if (d.at, d.pa) not in present)], key=dial_key)
    dropped = max(0, len(merged) - cap)
    return merged[dropped:], dropped


def guard_holds(in_store: int, in_source: int, ratio: float, minimum: int) -> bool:
    """The window guard: True (the run only adds) when at least `minimum` dials are stored inside
    the window (and at least one) and the source returned none, or fewer than `ratio` times the
    stored ones. A ratio of 0 switches the guard off (nothing is fewer than none)."""
    return (
        ratio > 0
        and in_store > 0
        and in_store >= minimum
        and (in_source == 0 or in_source < ratio * in_store)
    )


def unpack(
    dialled_at: Sequence[datetime], duration_ms: Sequence[int | None], pas: Sequence[int | None]
) -> list[Dial]:
    return [Dial(a, m, p) for a, m, p in zip(dialled_at or (), duration_ms or (), pas or (), strict=True)]


def packed_row(lead_id: str, dials: Sequence[Dial], synced_at: datetime) -> tuple[Any, ...]:
    """The parameters of `UPSERT` for one lead (empty arrays and null bounds when no dial is left)."""
    return (
        lead_id,
        dials[0].at if dials else None,
        dials[-1].at if dials else None,
        synced_at,
        [d.at for d in dials],
        [d.duration_ms for d in dials],
        [d.pa for d in dials],
    )


STORED_CALL_IDS = "select call_id from worker.call where call_id = any(%s)"

OVERLAPPING = """
select lead_id, dialled_at, duration_ms, pa_person_ids from worker.lead_dial
 where last_at >= %(lo)s and (%(hi)s::timestamptz is null or first_at < %(hi)s)
"""

OF_LEADS = (
    "select lead_id, dialled_at, duration_ms, pa_person_ids from worker.lead_dial where lead_id = any(%s)"
)

UPSERT = """
insert into worker.lead_dial as t
       (lead_id, first_at, last_at, synced_at, dialled_at, duration_ms, pa_person_ids)
values (%s, %s, %s, %s, %s::timestamptz[], %s::integer[], %s::integer[])
on conflict (lead_id) do update
   set first_at = excluded.first_at, last_at = excluded.last_at, synced_at = excluded.synced_at,
       dialled_at = excluded.dialled_at, duration_ms = excluded.duration_ms,
       pa_person_ids = excluded.pa_person_ids
 where (t.dialled_at, t.duration_ms, t.pa_person_ids)
       is distinct from (excluded.dialled_at, excluded.duration_ms, excluded.pa_person_ids)
"""


def read_packed(conn: psycopg.Connection, lead_ids: Sequence[str], batch: int) -> dict[str, list[Dial]]:
    out: dict[str, list[Dial]] = {}
    for i in range(0, len(lead_ids), batch):
        for lead_id, a, m, p in conn.execute(OF_LEADS, [list(lead_ids[i : i + batch])]).fetchall():
            out[lead_id] = unpack(a, m, p)
    return out


def stored_call_ids(conn: psycopg.Connection, call_ids: Sequence[str], batch: int) -> set[str]:
    """The call ids among these that have a call row (calls written in this transaction count)."""
    found: set[str] = set()
    for i in range(0, len(call_ids), batch):
        found.update(r[0] for r in conn.execute(STORED_CALL_IDS, [list(call_ids[i : i + batch])]).fetchall())
    return found


def write_packed(conn: psycopg.Connection, rows: Sequence[tuple[Any, ...]], batch: int) -> None:
    with conn.cursor() as cur:
        for i in range(0, len(rows), batch):
            cur.executemany(UPSERT, rows[i : i + batch])


def state_detail(conn: psycopg.Connection) -> dict[str, Any]:
    return dict(bookkeeping.get_state(conn, LANE, STATE).detail)


def update_state(conn: psycopg.Connection, **changes: Any) -> bool:
    """Change some keys of sync_state facts / dials (read, change, write back, in the caller's
    transaction). Writes nothing when nothing changes. Returns True when it wrote."""
    state = bookkeeping.get_state(conn, LANE, STATE)
    detail = {**state.detail, **changes}
    if detail == state.detail:
        return False
    return bookkeeping.put_state(conn, LANE, STATE, watermark=None, detail=detail)
