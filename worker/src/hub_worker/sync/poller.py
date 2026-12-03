"""The transcript poller (design 7.3, 7.4): detect new transcript rows, record every one of them
in `private.transcript_seen`, and move each to a job or a closed state with a reason.

States of a seen row (the five the schema allows):
- pending_lead: the lead, or the call row, is not in Supabase yet. Re-checked on every poll and
  after every facts sync; closed after 48 hours (`not_india_or_unknown`, `lead_not_loaded`,
  `call_not_loaded`). With HUB_FACTS_CALLS_KEEP=talked an unanswered dial has no call row, so a
  transcript of one waits here as `call_not_loaded` and closes after the 48 hours: no job, no
  query to the source (the re-check reads the database only), at most one retry counted per facts
  run. `PollReport.waiting_for_call` and `closed_call_not_loaded` count them.
- waiting_qualification: the lead has no call over 5 minutes yet. When one arrives, every waiting
  row of that lead is queued in the same pass. Closed after 60 days (`never_qualified`).
- not_eligible: final, with a reason (`after_sale`, `erasure_suppressed`, `lead_removed`,
  `call_lead_mismatch`) and closed_at.
- closed: final, with a reason (the time-outs above, `superseded`, `transcript_status_<status>`,
  `invalid_lead_id`) and closed_at.
- job_created: an analysis job exists for the row.

Every detected row is recorded before the watermark moves, in the same transaction, and the
watermark only moves forward, so advancing it never drops a row (B2a). Evaluating a row is a pure
function of the row, the facts in the database and the time, so polling the same data twice
changes nothing.

Two checks of design 7.3 are made later, by the job runner, because they need the text and the
detect query never selects it: the 300-character minimum (a short text is skipped with
`queue.skip(..., call_state='no_transcript')`) and the length-based choice between rows of one
call (here the newest `processing_timestamp` wins).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

import psycopg

from hub_worker.db import bookkeeping, queue
from hub_worker.db.connection import DEFAULT_TIMEOUTS, Timeouts, transaction
from hub_worker.db.queue import Job
from hub_worker.logs import get_logger
from hub_worker.sources.transcripts import TranscriptKey, TranscriptRow, TranscriptSource
from hub_worker.sync.settings import PollerSettings
from hub_worker.workdays import ist_date

log = get_logger(__name__)

LANE = "analysis"
SOURCE = "transcripts"
OPEN_STATES = ("pending_lead", "waiting_qualification")
FINAL_STATES = ("job_created", "not_eligible", "closed")
_LEAD_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_STATUS_SLUG_RE = re.compile(r"[^a-z0-9]+")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_BATCH = 1000


@dataclass(frozen=True)
class SeenRow:
    call_id: str
    transcript_id: str
    hubspot_id: str | None
    processing_timestamp: datetime | None
    first_seen_at: datetime
    state: str
    reason: str | None
    transcript_status: str | None


@dataclass(frozen=True)
class CallFact:
    lead_id: str
    started_at: datetime
    duration_ms: int | None


@dataclass(frozen=True)
class LeadFact:
    sale_date: date | None
    removed: bool


@dataclass
class Facts:
    """What evaluation needs to know, loaded once per pass."""

    india_ids: set[str] = field(default_factory=set)
    suppressed: set[str] = field(default_factory=set)
    leads: dict[str, LeadFact] = field(default_factory=dict)
    calls: dict[str, CallFact] = field(default_factory=dict)
    qualified: set[str] = field(default_factory=set)
    # call id -> the (call_id, transcript_id) of its newest completed transcript
    current: dict[str, tuple[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    state: str
    reason: str | None

    @property
    def final(self) -> bool:
        return self.state in FINAL_STATES


@dataclass
class PollReport:
    detected: int = 0
    new_rows: int = 0
    rejected: int = 0
    jobs_created: int = 0
    changes: Counter[str] = field(default_factory=Counter)
    watermark: datetime | None = None
    still_open: int = 0
    # rows whose lead is loaded but whose call has no row: still waiting (`call_not_loaded`), and
    # closed in this pass after the wait. With HUB_FACTS_CALLS_KEEP=talked a transcript of a dial
    # that was not kept stays here until it closes; it never becomes a job.
    waiting_for_call: int = 0
    closed_call_not_loaded: int = 0


def _completed(status: str | None) -> bool:
    return status is None or status == "completed"


def decide(row: SeenRow, facts: Facts, now: datetime, settings: PollerSettings) -> Decision:
    """The state a seen row should be in now. Pure: no database access."""
    if not _completed(row.transcript_status):
        slug = _STATUS_SLUG_RE.sub("_", (row.transcript_status or "").lower()).strip("_")[:40] or "unknown"
        return Decision("closed", f"transcript_status_{slug}")
    lead_id = row.hubspot_id
    if lead_id is None or not _LEAD_ID_RE.fullmatch(lead_id):
        return Decision("closed", "invalid_lead_id")
    if lead_id in facts.suppressed:
        return Decision("not_eligible", "erasure_suppressed")
    pending_expired = now - row.first_seen_at >= settings.pending_close_after
    if lead_id not in facts.india_ids:
        if pending_expired:
            return Decision("closed", "not_india_or_unknown")
        return Decision("pending_lead", "unknown_lead")
    lead = facts.leads.get(lead_id)
    if lead is None:
        return (
            Decision("closed", "lead_not_loaded")
            if pending_expired
            else Decision("pending_lead", "lead_not_loaded")
        )
    if lead.removed:
        return Decision("not_eligible", "lead_removed")
    call = facts.calls.get(row.call_id)
    if call is None:
        return (
            Decision("closed", "call_not_loaded")
            if pending_expired
            else Decision("pending_lead", "call_not_loaded")
        )
    if call.lead_id != lead_id:
        return Decision("not_eligible", "call_lead_mismatch")
    if facts.current.get(row.call_id, (row.call_id, row.transcript_id)) != (row.call_id, row.transcript_id):
        return Decision("closed", "superseded")
    if lead.sale_date is not None and ist_date(call.started_at) > lead.sale_date:
        return Decision("not_eligible", "after_sale")
    if lead_id not in facts.qualified:
        if now - row.first_seen_at >= settings.waiting_close_after:
            return Decision("closed", "never_qualified")
        return Decision("waiting_qualification", "lead_not_qualified")
    return Decision("job_created", None)


# ---------------------------------------------------------------------------
# Database side
# ---------------------------------------------------------------------------

_OPEN_ROWS = """
select call_id, transcript_id, hubspot_id, processing_timestamp, first_seen_at, state, reason,
       transcript_status
  from worker.transcript_seen
 where state in ('pending_lead', 'waiting_qualification')
 order by first_seen_at, call_id, transcript_id
"""

_INSERT_SEEN = """
insert into worker.transcript_seen
       (call_id, transcript_id, hubspot_id, processing_timestamp, transcript_status, source_call_at,
        first_seen_at, state, reason)
select u.call_id, u.transcript_id, u.hubspot_id, u.processing_timestamp, u.transcript_status,
       u.source_call_at,
       %s, 'pending_lead', 'new'
  from unnest(%s::text[], %s::text[], %s::text[], %s::timestamptz[], %s::text[], %s::timestamptz[])
       as u (call_id, transcript_id, hubspot_id, processing_timestamp, transcript_status, source_call_at)
on conflict (call_id, transcript_id) do nothing
returning call_id, transcript_id
"""

_QUALIFIED = """
select distinct c.lead_id
  from worker.call c
  join worker.lead l on l.lead_id = c.lead_id
 where c.lead_id = any(%s)
   and c.duration_ms > %s
   and (l.sale_date is null or (c.started_at at time zone 'Asia/Kolkata')::date <= l.sale_date)
"""

_UPDATE_SEEN = """
update worker.transcript_seen
   set state = %s, reason = %s,
       closed_at = case when %s then coalesce(closed_at, %s) end,
       retries = retries + %s
 where call_id = %s and transcript_id = %s
"""

_CALL_NO_TRANSCRIPT = """
update worker.call
   set analysis_state = 'no_transcript', state_changed_at = now()
 where call_id = %s and transcript_id is null and analysis_state in ('logged', 'waiting_transcript')
"""


def _load_facts(conn: psycopg.Connection, rows: Sequence[SeenRow], settings: PollerSettings) -> Facts:
    lead_ids = sorted({r.hubspot_id for r in rows if r.hubspot_id and _LEAD_ID_RE.fullmatch(r.hubspot_id)})
    call_ids = sorted({r.call_id for r in rows})
    facts = Facts()
    facts.india_ids = {
        r[0]
        for r in conn.execute(
            "select lead_id from worker.india_lead_id where lead_id = any(%s)", [lead_ids]
        ).fetchall()
    }
    facts.suppressed = {
        r[0]
        for r in conn.execute(
            "select lead_id from worker.erasure_suppression where lead_id = any(%s)", [lead_ids]
        ).fetchall()
    }
    facts.leads = {
        r[0]: LeadFact(r[1], r[2] is not None)
        for r in conn.execute(
            "select lead_id, sale_date, removed_at from worker.lead where lead_id = any(%s)", [lead_ids]
        ).fetchall()
    }
    facts.calls = {
        r[0]: CallFact(r[1], r[2], r[3])
        for r in conn.execute(
            "select call_id, lead_id, started_at, duration_ms from worker.call where call_id = any(%s)",
            [call_ids],
        ).fetchall()
    }
    facts.qualified = {r[0] for r in conn.execute(_QUALIFIED, [lead_ids, settings.qualify_ms]).fetchall()}
    best: dict[str, tuple[datetime, str]] = {}
    for call_id, transcript_id, processed, status in conn.execute(
        "select call_id, transcript_id, processing_timestamp, transcript_status"
        " from worker.transcript_seen where call_id = any(%s)",
        [call_ids],
    ).fetchall():
        if not _completed(status):
            continue
        rank = (processed or _EPOCH, transcript_id)
        if call_id not in best or rank > best[call_id]:
            best[call_id] = rank
    facts.current = {call_id: (call_id, rank[1]) for call_id, rank in best.items()}
    return facts


def _evaluate_open(
    conn: psycopg.Connection,
    now: datetime,
    settings: PollerSettings,
    report: PollReport,
    *,
    count_retry: bool,
) -> None:
    rows = [SeenRow(*r) for r in conn.execute(_OPEN_ROWS).fetchall()]
    if not rows:
        return
    facts = _load_facts(conn, rows, settings)
    for row in rows:
        decision = decide(row, facts, now, settings)
        if decision.state == "job_created":
            call = facts.calls[row.call_id]
            created = queue.enqueue(
                conn,
                call_id=row.call_id,
                transcript_id=row.transcript_id,
                lead_id=row.hubspot_id,
                priority=queue.priority_for(
                    call.started_at, call.duration_ms, now, long_call_ms=settings.qualify_ms
                ),
            )
            report.jobs_created += int(created)
        elif (
            decision.state == "closed"
            and decision.reason
            and decision.reason.startswith("transcript_status_")
        ):
            conn.execute(_CALL_NO_TRANSCRIPT, [row.call_id])
        changed = (decision.state, decision.reason) != (row.state, row.reason)
        retry = count_retry and not decision.final
        if changed or retry:
            conn.execute(
                _UPDATE_SEEN,
                [
                    decision.state,
                    decision.reason,
                    decision.final and decision.state != "job_created",
                    now,
                    1 if retry else 0,
                    row.call_id,
                    row.transcript_id,
                ],
            )
        if changed:
            report.changes[decision.state] += 1
        if not decision.final:
            report.still_open += 1
        if decision.reason == "call_not_loaded":
            if decision.final:
                report.closed_call_not_loaded += 1
            else:
                report.waiting_for_call += 1


def _clean(rows: Iterable[TranscriptRow]) -> tuple[list[TranscriptRow], int]:
    """Rows the table can hold, one per key (the newest processing time wins), and how many were
    refused because their key cannot be stored."""
    kept: dict[tuple[str, str], TranscriptRow] = {}
    rejected = 0
    for row in rows:
        if not row.call_id or not row.transcript_id or len(row.call_id) > 64 or len(row.transcript_id) > 128:
            rejected += 1
            continue
        for ts in (row.processing_timestamp, row.source_call_at):
            if ts is not None and ts.tzinfo is None:
                raise ValueError("transcript source returned a naive timestamp")
        hubspot_id = row.hubspot_id if row.hubspot_id is None or len(row.hubspot_id) <= 64 else None
        status = None if row.status is None else row.status[:40]
        row = TranscriptRow(
            row.call_id, row.transcript_id, hubspot_id, status, row.processing_timestamp, row.source_call_at
        )
        key = (row.call_id, row.transcript_id)
        old = kept.get(key)
        if old is None or (row.processing_timestamp or _EPOCH) > (old.processing_timestamp or _EPOCH):
            kept[key] = row
    return sorted(kept.values(), key=lambda r: (r.call_id, r.transcript_id)), rejected


def _record(conn: psycopg.Connection, rows: Sequence[TranscriptRow], now: datetime) -> int:
    new = 0
    for i in range(0, len(rows), _BATCH):
        chunk = rows[i : i + _BATCH]
        new += len(
            conn.execute(
                _INSERT_SEEN,
                [
                    now,
                    [r.call_id for r in chunk],
                    [r.transcript_id for r in chunk],
                    [r.hubspot_id for r in chunk],
                    [r.processing_timestamp for r in chunk],
                    [r.status for r in chunk],
                    [r.source_call_at for r in chunk],
                ],
            ).fetchall()
        )
    return new


def poll(
    conn: psycopg.Connection,
    source: TranscriptSource,
    settings: PollerSettings | None = None,
    *,
    now: datetime | None = None,
    sweep: bool = False,
    timeouts: Timeouts = DEFAULT_TIMEOUTS,
) -> PollReport:
    """One poll (every 5 minutes), or with `sweep=True` the nightly wide sweep (60 days of
    partitions, no watermark filter, watermark left as it is)."""
    settings = settings or PollerSettings()
    with transaction(conn, timeouts):
        db_now = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
        state = bookkeeping.get_state(conn, LANE, SOURCE)
    now = now or db_now
    window_start = now - (settings.sweep_window if sweep else settings.window)
    processed_after = None if sweep or state.watermark is None else state.watermark - settings.overlap

    detected = source.detect(call_window_start=window_start, processed_after=processed_after)
    rows, rejected = _clean(detected)
    report = PollReport(detected=len(detected), rejected=rejected, watermark=state.watermark)
    if rejected:
        log.warning(
            "transcript poll: %d rows without a usable call or transcript id were not recorded", rejected
        )

    with transaction(conn, timeouts):
        report.new_rows = _record(conn, rows, now)
        _evaluate_open(conn, now, settings, report, count_retry=False)
        if not sweep:
            stamps = [r.processing_timestamp for r in rows if r.processing_timestamp is not None]
            if stamps:
                bookkeeping.put_state(conn, LANE, SOURCE, watermark=max(stamps), detail={})
                report.watermark = max([*stamps, *([state.watermark] if state.watermark else [])])
    if report.new_rows or report.jobs_created:
        log.info(
            "transcript poll: %d detected, %d new, %d jobs created, %d still open (%d waiting for a call)",
            report.detected,
            report.new_rows,
            report.jobs_created,
            report.still_open,
            report.waiting_for_call,
        )
    return report


def recheck_open(
    conn: psycopg.Connection,
    settings: PollerSettings | None = None,
    *,
    now: datetime | None = None,
    timeouts: Timeouts = DEFAULT_TIMEOUTS,
) -> PollReport:
    """Re-check every pending and waiting row; run after each facts sync. Rows that stay open
    count one more retry."""
    settings = settings or PollerSettings()
    report = PollReport()
    with transaction(conn, timeouts):
        now = now or conn.execute("select now()").fetchone()[0]  # type: ignore[index]
        _evaluate_open(conn, now, settings, report, count_retry=True)
    return report


def transcript_keys(conn: psycopg.Connection, jobs: Sequence[Job]) -> list[TranscriptKey]:
    """What the job runner passes to `TranscriptSource.fetch_text` for claimed jobs."""
    if not jobs:
        return []
    with queue.unit_of_work(conn):
        rows = conn.execute(
            """select s.call_id, s.transcript_id, s.hubspot_id, s.source_call_at
                 from worker.transcript_seen s
                where (s.call_id, s.transcript_id) in
                      (select u.c, u.t from unnest(%s::text[], %s::text[]) as u (c, t))
                  and s.hubspot_id is not null""",
            [[j.call_id for j in jobs], [j.transcript_id for j in jobs]],
        ).fetchall()
    return [TranscriptKey(r[0], r[1], r[2], r[3]) for r in rows]
