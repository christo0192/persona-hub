"""The transcript poller (design 7.3, 7.4): detect new transcript rows, record every one of them
in `private.transcript_seen`, and move each to a job or a closed state with a reason.

States of a seen row (the five the schema allows):
- pending_lead: the lead, or the call row, is not in Supabase yet. Re-checked on every poll and
  after every facts sync; closed after 48 hours (`not_india_or_unknown`, `lead_not_loaded`,
  `call_not_loaded`). With HUB_FACTS_CALLS_KEEP=talked an unanswered dial has no call row, so a
  transcript of one waits here as `call_not_loaded` and closes after the 48 hours: no job, no
  query to the source (the re-check reads the database only), no write until its decision changes.
  `PollReport.waiting_for_call` and `closed_call_not_loaded` count them. A row of a lead
  that was removed with its analysis and stored again waits as `restore_pending` while its
  restore is pending (hub_worker.archive.restore), never closed by the 48 hours meanwhile: the
  restore resolves it (at the latest after HUB_RESTORE_WAIT_HOURS), so a new call is never
  analysed against an empty state while the restore is still possible.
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

An open row is written only when its decision (state or reason) differs from the one it holds, by
the poll and by every re-check alike: most open rows stay as they are from one pass to the next,
and rewriting them would only grow the table and its indexes. So no pass counts its re-checks: the
column `retries` is no longer written (new rows hold 0, older rows the count they had) and nothing
reads it. How long a row has waited is its `first_seen_at`, which the time-outs use.

The 5-minute poll records every row it detects (a new lead's first call must not wait for the
night). The nightly sweep (`sweep=True`, HUB_SWEEP_DAYS of partitions) records only the rows that
can matter, because the source lists calls of every country and most of them never will: a row is
recorded only when its status is completed (or absent), its lead id is a lead in `worker.lead`
whose id is an India lead id (every loaded lead's is; a lead without one could only close as
`not_india_or_unknown`), and its call id has a row in `worker.call` or its source call time is
within the last HUB_SWEEP_RECENT_DAYS days (the call may still load; a future source time does
not count as recent). Every other row is counted by reason (`not_completed`, `lead_not_loaded`,
`call_not_loaded`; `PollReport.skipped`) and not recorded. Nothing is lost by that, only delayed:
the sweep reads the whole window every night, so a row skipped tonight is seen again tomorrow and
recorded the night its lead or call row has arrived. The lead and call ids are looked up in
batches of `_LOOKUP_BATCH` in one short read transaction before the existing record-and-evaluate
transaction, so for 400,000 detected rows the filter costs about one query per 5,000 distinct
lead ids plus one per 5,000 call ids still in question. The sweep moves no watermark.

Final rows are deleted later by `worker.prune_seen` (the nightly prune_history step): useless
closed rows a day after closing, every other final row once its source call time is older than
`PollerSettings.seen_keep_days` (the sweep window plus 15 days), so the sweep never meets a pruned
row again; and an analysis job is never deleted and its key is unique, so a call is never queued
twice even if a row were recorded again.

Two checks of design 7.3 are made later, by the job runner, because they need the text and the
detect query never selects it: the 300-character minimum (a short text is skipped with
`queue.skip(..., call_state='no_transcript')`) and the length-based choice between rows of one
call (here the newest `processing_timestamp` wins).

Caption rows (hub_worker.captions: rows without a transcript id, given a synthetic one by the
source) are recorded only with HUB_CAPTIONS_MODE on; otherwise they are counted. Which row of a
call is current: a caption read that is done stands (any other row of the call closes
`captions_read`, no second model run); while one runs the call's other rows wait
(`read_in_progress`, never closed meanwhile); otherwise a real id beats a caption whatever the
processing times, then the newest wins (`captions.ids.rank`). The analysis jobs of a pass's calls
are read only when one of them has a caption row, so the real-id flow reads exactly what it did.
The 5-minute poll records caption rows of its window uncapped; the sweep records older ones not
seen yet, newest source call time first, at most HUB_CAPTIONS_CATCHUP_PER_NIGHT a night.

`would_queue` answers, read only, which detected rows a poll would queue now and why the others
would not be: the same cleaning, facts and `decide`, nothing written (the caption check command).
"""

from __future__ import annotations

import random
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

import psycopg
from psycopg import errors as pg_errors

from hub_worker.captions.ids import is_caption_id
from hub_worker.captions.ids import rank as caption_rank
from hub_worker.captions.settings import CaptionSettings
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
# ids a sweep looks up in one statement (an array parameter against a primary key)
_LOOKUP_BATCH = 5000
# recheck_open: open rows per transaction (each batch its own short transaction, a heartbeat
# between batches and after each `_WRITE_BATCH` rows decided); 0 re-checks every open row in one
# transaction, as before
RECHECK_BATCH = 2000
# A re-check batch whose transaction ends in a lock conflict with another writer (the poll writes
# the same rows and jobs, in its own order) is rolled back and tried once more after a short
# pause; when that fails too, the batch is skipped: its rows stay open and the next poll decides
# them again. Any other error propagates.
_CONFLICTS = (pg_errors.DeadlockDetected, pg_errors.SerializationFailure, pg_errors.LockNotAvailable)
_CONFLICT_PAUSE_S = (0.2, 1.0)


def _pause() -> None:
    time.sleep(random.uniform(*_CONFLICT_PAUSE_S))


# why the nightly sweep did not record a detected row
SKIP_REASONS = ("not_completed", "lead_not_loaded", "call_not_loaded")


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
    # leads removed with their analysis and stored again, whose restore is pending: their
    # transcripts wait (hub_worker.archive.restore)
    restoring: set[str] = field(default_factory=set)
    # calls with a caption transcript (hub_worker.captions): the caption key whose analysis job is
    # done (it stands: no other row of the call is read), and the caption keys being read now
    caption_done: dict[str, str] = field(default_factory=dict)
    caption_running: dict[str, set[str]] = field(default_factory=dict)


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
    # the sweep only: detected rows not recorded, by reason (SKIP_REASONS); empty for a poll
    skipped: Counter[str] = field(default_factory=Counter)
    # the re-checks only: batches given up after a lock conflict on both tries, and their rows
    # (still open: the next poll decides them again)
    batches_skipped: int = 0
    rows_skipped: int = 0
    # caption rows (hub_worker.captions): detected with a synthetic id, recorded (only with the
    # mode on), and the completed rows without an id the source counted (with the mode off: not
    # read). The sweep only: caption rows left for a later night by the catch-up cap, and caption
    # rows already recorded
    captions_detected: int = 0
    captions_recorded: int = 0
    captions_no_id: int = 0
    captions_deferred: int = 0
    captions_already_seen: int = 0

    def add(self, part: PollReport) -> None:
        """Count a committed re-check batch's decisions in this total."""
        self.jobs_created += part.jobs_created
        self.changes.update(part.changes)
        self.still_open += part.still_open
        self.waiting_for_call += part.waiting_for_call
        self.closed_call_not_loaded += part.closed_call_not_loaded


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
    if lead_id in facts.restoring:
        # never closed while the restore is pending: the restore resolves it (restored, or failed,
        # at the latest when HUB_RESTORE_WAIT_HOURS have passed), then the row is decided again
        return Decision("pending_lead", "restore_pending")
    call = facts.calls.get(row.call_id)
    if call is None:
        return (
            Decision("closed", "call_not_loaded")
            if pending_expired
            else Decision("pending_lead", "call_not_loaded")
        )
    if call.lead_id != lead_id:
        return Decision("not_eligible", "call_lead_mismatch")
    # a caption read that is done stands (no second model run); one in flight makes the call's
    # other rows wait for its end (never closed meanwhile)
    done = facts.caption_done.get(row.call_id)
    if done is not None and done != row.transcript_id:
        return Decision("closed", "captions_read")
    running = facts.caption_running.get(row.call_id)
    if done is None and running and row.transcript_id not in running:
        return Decision("pending_lead", "read_in_progress")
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

# the open rows' keys in the order _OPEN_ROWS gives them (recheck_open in batches)
_OPEN_KEYS = """
select call_id, transcript_id
  from worker.transcript_seen
 where state in ('pending_lead', 'waiting_qualification')
 order by first_seen_at, call_id, transcript_id
"""

# one batch of those rows, still open, in the same order
_OPEN_ROWS_OF = """
select call_id, transcript_id, hubspot_id, processing_timestamp, first_seen_at, state, reason,
       transcript_status
  from worker.transcript_seen
 where state in ('pending_lead', 'waiting_qualification')
   and (call_id, transcript_id) in (select u.c, u.t from unnest(%s::text[], %s::text[]) as u (c, t))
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

# The decisions of up to `_WRITE_BATCH` rows in one statement: for each row its new state and
# reason, and whether it closes now (final, not a job: closed_at kept if set, else the decision time;
# any other decision clears closed_at). Only rows whose decision changed are handed to it. Like the
# row-by-row update it replaced, it has no guard on the state it read: it writes the decision
# whatever the row holds by then, and closed_at is taken from the row as it is when written. Keys
# are primary keys of rows read in the same transaction, so each appears once.
_UPDATE_SEEN = """
update worker.transcript_seen s
   set state = u.state, reason = u.reason,
       closed_at = case when u.closing then coalesce(s.closed_at, %s::timestamptz) end
  from unnest(%s::text[], %s::text[], %s::text[], %s::text[], %s::boolean[])
       as u (call_id, transcript_id, state, reason, closing)
 where s.call_id = u.call_id and s.transcript_id = u.transcript_id
"""

# rows of one evaluation decided together, their changes written together (at most one _UPDATE_SEEN
# and one _CALL_NO_TRANSCRIPT each, then a heartbeat)
_WRITE_BATCH = 2000

# The sweep's lookups: which of the detected lead ids are loaded India leads, and which of the
# detected call ids have a call row.
_KNOWN_LEADS = """
select l.lead_id
  from worker.lead l
 where l.lead_id = any(%s)
   and exists (select 1 from worker.india_lead_id i where i.lead_id = l.lead_id)
"""

_KNOWN_CALLS = "select c.call_id from worker.call c where c.call_id = any(%s)"

# the stored leads whose restore is pending (at most 10000 ids a call)
_RESTORING = "select worker.restore_pending_among(%s)"
_RESTORING_BATCH = 10_000

# the calls of rows closed for their transcript status (an id may repeat: a call is updated once,
# as the second of two row-by-row updates found nothing left to change)
_CALL_NO_TRANSCRIPT = """
update worker.call
   set analysis_state = 'no_transcript', state_changed_at = now()
 where call_id = any(%s::text[]) and transcript_id is null
   and analysis_state in ('logged', 'waiting_transcript')
"""


def _load_facts(
    conn: psycopg.Connection,
    rows: Sequence[SeenRow],
    settings: PollerSettings,
    unrecorded: Sequence[SeenRow] = (),
) -> Facts:
    """The facts for `rows`. `unrecorded` (`would_queue` only): rows not in transcript_seen, ranked
    among a call's rows as if they had been recorded."""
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
    stored = sorted(facts.leads)
    for i in range(0, len(stored), _RESTORING_BATCH):
        facts.restoring.update(
            r[0] for r in conn.execute(_RESTORING, [stored[i : i + _RESTORING_BATCH]]).fetchall()
        )
    # the current row of a call: a real id beats a caption, then the newest processing time
    # (captions.ids.rank; among real ids alone the order it always was)
    best: dict[str, tuple[int, datetime, str]] = {}
    with_captions: set[str] = set()
    for call_id, transcript_id, processed, status in conn.execute(
        "select call_id, transcript_id, processing_timestamp, transcript_status"
        " from worker.transcript_seen where call_id = any(%s)",
        [call_ids],
    ).fetchall():
        if is_caption_id(transcript_id):
            with_captions.add(call_id)
        if not _completed(status):
            continue
        rank = caption_rank(transcript_id, processed)
        if call_id not in best or rank > best[call_id]:
            best[call_id] = rank
    for r in unrecorded:
        if is_caption_id(r.transcript_id):
            with_captions.add(r.call_id)
        if not _completed(r.transcript_status):
            continue
        rank = caption_rank(r.transcript_id, r.processing_timestamp)
        if r.call_id not in best or rank > best[r.call_id]:
            best[r.call_id] = rank
    facts.current = {call_id: (call_id, rank[2]) for call_id, rank in best.items()}
    if with_captions:
        # only calls with a caption row: whether a caption read of theirs is done or running
        for call_id, transcript_id, state in conn.execute(
            "select call_id, transcript_id, state from worker.analysis_job where call_id = any(%s)",
            [sorted(with_captions)],
        ).fetchall():
            if not is_caption_id(transcript_id):
                continue
            if state == "done":
                facts.caption_done[call_id] = transcript_id
            elif state == "running":
                facts.caption_running.setdefault(call_id, set()).add(transcript_id)
    return facts


def _evaluate_open(
    conn: psycopg.Connection,
    now: datetime,
    settings: PollerSettings,
    report: PollReport,
    *,
    keys: Sequence[tuple[str, str]] | None = None,
    beat: Callable[[], None] | None = None,
) -> None:
    """Decide every open row (`keys`: only those of them, still open) and write those whose decision
    changed. `report` counts the decisions, so a row left as it is still counts as open.

    `_WRITE_BATCH` rows at a time: each row's decision is made in memory and its job created at
    once (in row order, as before), then the batch's changed rows are written in one statement and
    the calls of rows closed for their transcript status in one more, then `beat` (the loop's
    heartbeat). The statements per batch do not grow with its rows. Writing a batch's call updates
    after its jobs leaves the same calls as writing them row by row: a new job gives its call a
    transcript id, after which the no-transcript update (only for a call without one) finds nothing
    to change, and before which the job's update overwrites what it set; a job that already
    existed changes no call."""
    if keys is None:
        rows = [SeenRow(*r) for r in conn.execute(_OPEN_ROWS).fetchall()]
    else:
        rows = [
            SeenRow(*r)
            for r in conn.execute(_OPEN_ROWS_OF, [[k[0] for k in keys], [k[1] for k in keys]]).fetchall()
        ]
    if not rows:
        return
    facts = _load_facts(conn, rows, settings)
    for start in range(0, len(rows), _WRITE_BATCH):
        no_transcript: list[str] = []
        updates: list[tuple[str, str, str, str | None, bool]] = []
        for row in rows[start : start + _WRITE_BATCH]:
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
                no_transcript.append(row.call_id)
            if (decision.state, decision.reason) != (row.state, row.reason):
                updates.append(
                    (
                        row.call_id,
                        row.transcript_id,
                        decision.state,
                        decision.reason,
                        decision.final and decision.state != "job_created",
                    )
                )
                report.changes[decision.state] += 1
            if not decision.final:
                report.still_open += 1
            if decision.reason == "call_not_loaded":
                if decision.final:
                    report.closed_call_not_loaded += 1
                else:
                    report.waiting_for_call += 1
        if no_transcript:
            conn.execute(_CALL_NO_TRANSCRIPT, [no_transcript])
        if updates:
            conn.execute(_UPDATE_SEEN, [now, *(list(column) for column in zip(*updates, strict=True))])
        if beat is not None:
            beat()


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


def _existing(conn: psycopg.Connection, statement: str, ids: Sequence[str]) -> set[str]:
    """The ids of `ids` that `statement` (one array parameter) returns, `_LOOKUP_BATCH` at a time."""
    found: set[str] = set()
    for i in range(0, len(ids), _LOOKUP_BATCH):
        found.update(r[0] for r in conn.execute(statement, [list(ids[i : i + _LOOKUP_BATCH])]).fetchall())
    return found


def _worth_recording(
    conn: psycopg.Connection,
    rows: Sequence[TranscriptRow],
    now: datetime,
    settings: PollerSettings,
    timeouts: Timeouts,
) -> tuple[list[TranscriptRow], Counter[str]]:
    """The sweep's filter (module text): the rows to record, and the others counted by reason.
    Reads only, in one short transaction of batched lookups."""
    skipped: Counter[str] = Counter()
    completed: list[TranscriptRow] = []
    for row in rows:
        if not _completed(row.status):
            skipped["not_completed"] += 1
        elif row.hubspot_id is None or not _LEAD_ID_RE.fullmatch(row.hubspot_id):
            skipped["lead_not_loaded"] += 1
        else:
            completed.append(row)
    if not completed:
        return [], skipped
    recent_from = now - settings.sweep_recent

    def recent(row: TranscriptRow) -> bool:
        return row.source_call_at is not None and recent_from <= row.source_call_at <= now

    with transaction(conn, timeouts):
        leads = _existing(conn, _KNOWN_LEADS, sorted({r.hubspot_id for r in completed if r.hubspot_id}))
        with_lead = [r for r in completed if r.hubspot_id in leads]
        skipped["lead_not_loaded"] += len(completed) - len(with_lead)
        calls = _existing(conn, _KNOWN_CALLS, sorted({r.call_id for r in with_lead if not recent(r)}))
    kept = [r for r in with_lead if r.call_id in calls or recent(r)]
    skipped["call_not_loaded"] += len(with_lead) - len(kept)
    return kept, +skipped


def _record(conn: psycopg.Connection, rows: Sequence[TranscriptRow], now: datetime) -> tuple[int, int]:
    """Record the rows not seen before: (how many, of them caption rows)."""
    new = captions = 0
    for i in range(0, len(rows), _BATCH):
        chunk = rows[i : i + _BATCH]
        inserted = conn.execute(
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
        new += len(inserted)
        captions += sum(1 for r in inserted if is_caption_id(r[1]))
    return new, captions


_SEEN_KEYS = """
select s.call_id, s.transcript_id
  from worker.transcript_seen s
 where (s.call_id, s.transcript_id) in (select u.c, u.t from unnest(%s::text[], %s::text[]) as u (c, t))
"""


def _caption_rows(
    conn: psycopg.Connection,
    rows: list[TranscriptRow],
    now: datetime,
    settings: PollerSettings,
    captions: CaptionSettings | None,
    report: PollReport,
    *,
    sweep: bool,
    timeouts: Timeouts,
) -> list[TranscriptRow]:
    """The rows to record, as far as caption rows go (hub_worker.captions). Caption rows are
    counted; they are recorded only with the mode on. The 5-minute poll records them all; the
    sweep records those of the poll window all, and of the older ones those not seen yet, newest
    source call time first, at most `catchup_per_night` (the rest wait for a later night)."""
    caption = [r for r in rows if is_caption_id(r.transcript_id)]
    report.captions_detected = len(caption)
    if not caption:
        return rows
    real = [r for r in rows if not is_caption_id(r.transcript_id)]
    if captions is None or not captions.on:
        return real  # dry run (or off): counted, never recorded
    if not sweep:
        return rows
    live_from = now - settings.window
    live = [r for r in caption if r.source_call_at is not None and r.source_call_at >= live_from]
    older = [r for r in caption if not (r.source_call_at is not None and r.source_call_at >= live_from)]
    seen: set[tuple[str, str]] = set()
    with transaction(conn, timeouts):
        for i in range(0, len(older), _LOOKUP_BATCH):
            part = older[i : i + _LOOKUP_BATCH]
            seen.update(
                (r[0], r[1])
                for r in conn.execute(
                    _SEEN_KEYS, [[p.call_id for p in part], [p.transcript_id for p in part]]
                ).fetchall()
            )
    fresh = [r for r in older if (r.call_id, r.transcript_id) not in seen]
    report.captions_already_seen = len(older) - len(fresh)
    fresh.sort(key=lambda r: (r.source_call_at or _EPOCH, r.call_id, r.transcript_id), reverse=True)
    taken = fresh[: captions.catchup_per_night]
    report.captions_deferred = len(fresh) - len(taken)
    return real + live + taken


def poll(
    conn: psycopg.Connection,
    source: TranscriptSource,
    settings: PollerSettings | None = None,
    *,
    now: datetime | None = None,
    sweep: bool = False,
    timeouts: Timeouts = DEFAULT_TIMEOUTS,
    captions: CaptionSettings | None = None,
) -> PollReport:
    """One poll (every 5 minutes), or with `sweep=True` the nightly wide sweep (60 days of
    partitions, no watermark filter, watermark left as it is, only the rows that can matter
    recorded: module text). `captions` (HUB_CAPTIONS_MODE): caption rows the source detected are
    recorded only with the mode on (`_caption_rows`); without it they are counted only."""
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
    counts = getattr(source, "last_detect_counts", None)
    if isinstance(counts, dict):
        report.captions_no_id = int(counts.get("no_id_completed", 0) or 0)
    if rejected:
        log.warning(
            "transcript poll: %d rows without a usable call or transcript id were not recorded", rejected
        )
    # the watermark follows every detected row, caption rows recorded or not
    stamped = list(rows)
    if sweep:
        # the 5-minute poll records everything it detects; only the sweep filters (module text)
        rows, report.skipped = _worth_recording(conn, rows, now, settings, timeouts)
    rows = _caption_rows(conn, rows, now, settings, captions, report, sweep=sweep, timeouts=timeouts)

    with transaction(conn, timeouts):
        report.new_rows, report.captions_recorded = _record(conn, rows, now)
        _evaluate_open(conn, now, settings, report)
        if not sweep:
            stamps = [r.processing_timestamp for r in stamped if r.processing_timestamp is not None]
            if stamps:
                bookkeeping.put_state(conn, LANE, SOURCE, watermark=max(stamps), detail={})
                report.watermark = max([*stamps, *([state.watermark] if state.watermark else [])])
    captions_note = (
        f"; captions: {report.captions_detected} detected, {report.captions_recorded} recorded"
        if report.captions_detected or report.captions_recorded
        else ""
    )
    if sweep:
        log.info(
            "transcript sweep: %d detected, %d new, %d skipped (not completed %d, lead not loaded %d,"
            " call not loaded %d), %d jobs created, %d still open (%d waiting for a call)%s",
            report.detected,
            report.new_rows,
            sum(report.skipped.values()),
            *(report.skipped.get(reason, 0) for reason in SKIP_REASONS),
            report.jobs_created,
            report.still_open,
            report.waiting_for_call,
            captions_note,
        )
    elif report.new_rows or report.jobs_created or captions_note:
        log.info(
            "transcript poll: %d detected, %d new, %d jobs created, %d still open (%d waiting for a call)%s",
            report.detected,
            report.new_rows,
            report.jobs_created,
            report.still_open,
            report.waiting_for_call,
            captions_note,
        )
    return report


@dataclass
class QueueCheck:
    """What the poller would do with detected rows: the rows it would queue (in the cleaned order)
    and the others counted by the decision's reason (`rejected`: a key the table cannot hold).
    `short`: of the queued, calls not longer than `PollerSettings.qualify_ms` (or of unknown
    length). Counts and keys only."""

    queued: list[TranscriptRow] = field(default_factory=list)
    left_out: Counter[str] = field(default_factory=Counter)
    short: int = 0


def would_queue(
    conn: psycopg.Connection,
    rows: Sequence[TranscriptRow],
    now: datetime,
    settings: PollerSettings | None = None,
    *,
    context: Sequence[TranscriptRow] = (),
    timeouts: Timeouts = DEFAULT_TIMEOUTS,
) -> QueueCheck:
    """Which of `rows` the poller would queue now, read only: the rows cleaned as a poll cleans
    them, taken as first seen `now`, decided with the poller's own `_load_facts` and `decide` in one
    read-only transaction (so the check command and the queue cannot drift). `context`: other
    detected rows of the same calls (a real transcript, say), ranked with them but not reported.
    Nothing is recorded, queued or changed."""
    settings = settings or PollerSettings()
    cleaned, rejected = _clean(rows)
    others, _ = _clean(context)

    def as_seen(r: TranscriptRow) -> SeenRow:
        return SeenRow(r.call_id, r.transcript_id, r.hubspot_id, r.processing_timestamp, now, "pending_lead",
                       "new", r.status)  # fmt: skip

    seen = [as_seen(r) for r in cleaned]
    result = QueueCheck()
    if rejected:
        result.left_out["rejected"] += rejected
    if not seen:
        return result
    with transaction(conn, timeouts):
        conn.execute("set transaction read only")
        facts = _load_facts(conn, seen, settings, unrecorded=[*seen, *(as_seen(r) for r in others)])
    for row, s in zip(cleaned, seen, strict=True):
        decision = decide(s, facts, now, settings)
        if decision.state != "job_created":
            result.left_out[decision.reason or decision.state] += 1
            continue
        result.queued.append(row)
        duration = facts.calls[row.call_id].duration_ms
        if duration is None or duration <= settings.qualify_ms:
            result.short += 1
    return result


def recheck_open(
    conn: psycopg.Connection,
    settings: PollerSettings | None = None,
    *,
    now: datetime | None = None,
    timeouts: Timeouts = DEFAULT_TIMEOUTS,
    beat: Callable[[], None] | None = None,
    batch_size: int = RECHECK_BATCH,
) -> PollReport:
    """Re-check every pending and waiting row; run after each facts sync. A row whose
    decision is unchanged is not written (module text).

    In batches of `batch_size` rows, each its own short transaction, with `beat` (the loop's
    heartbeat) between them and after each `_WRITE_BATCH` rows decided: the open rows are listed
    once, with the time every decision uses, and each batch decides those of its rows that are
    still open. A row's decision depends only on its own lead's and call's facts, which no
    decision changes, so the rows and counts are those of one transaction over every row
    (`batch_size` 0). A batch that meets a lock conflict (the poll writes the same rows and jobs)
    is tried once more, then skipped and counted in `batches_skipped` (`_run_batch`)."""
    settings = settings or PollerSettings()
    report = PollReport()
    if batch_size <= 0:
        # one batch of every open row, listed and decided in the same transaction
        def every_row(part: PollReport, size: list[int]) -> None:
            at = now or conn.execute("select now()").fetchone()[0]  # type: ignore[index]
            keys = [(r[0], r[1]) for r in conn.execute(_OPEN_KEYS).fetchall()]
            size[0] = len(keys)
            _evaluate_open(conn, at, settings, part, keys=keys, beat=beat)

        _run_batch(conn, timeouts, report, every_row, "re-check")
        return report
    with transaction(conn, timeouts):
        now = now or conn.execute("select now()").fetchone()[0]  # type: ignore[index]
        keys = [(r[0], r[1]) for r in conn.execute(_OPEN_KEYS).fetchall()]
    for i in range(0, len(keys), batch_size):
        if beat is not None:
            beat()
        batch = _batch_of(conn, now, settings, keys[i : i + batch_size], beat)
        _run_batch(conn, timeouts, report, batch, "re-check")
    if beat is not None:
        beat()
    return report


def _batch_of(
    conn: psycopg.Connection,
    now: datetime,
    settings: PollerSettings,
    keys: Sequence[tuple[str, str]],
    beat: Callable[[], None] | None,
) -> Callable[[PollReport, list[int]], None]:
    def work(part: PollReport, size: list[int]) -> None:
        size[0] = len(keys)
        _evaluate_open(conn, now, settings, part, keys=keys, beat=beat)

    return work


def _run_batch(
    conn: psycopg.Connection,
    timeouts: Timeouts,
    total: PollReport,
    work: Callable[[PollReport, list[int]], None],
    what: str,
) -> None:
    """One re-check batch in its own transaction. `work` decides the batch's rows into a fresh
    report (and puts how many rows it has in its one-item list); the report is added to `total`
    only when the transaction commits, so a rolled-back try counts nothing (no job is reported
    twice). A lock conflict (`_CONFLICTS`) rolls the batch back and tries it once more after
    `_pause`; a second conflict skips it (counted, logged; its rows stay open). Any other error
    propagates."""
    size = [0]
    for attempt in (1, 2):
        part = PollReport()
        try:
            with transaction(conn, timeouts):
                work(part, size)
        except _CONFLICTS as exc:
            if attempt == 1:
                log.info("%s: a batch met a lock conflict (%s); trying it once more", what, exc.sqlstate)
                _pause()
                continue
            total.batches_skipped += 1
            total.rows_skipped += size[0]
            log.warning(
                "%s: a batch of %d rows met a lock conflict twice (%s); skipped, its rows stay open"
                " for the next poll",
                what,
                size[0],
                exc.sqlstate,
            )
            return
        total.add(part)
        return


_OPEN_KEYS_OF_LEADS = """
select call_id, transcript_id
  from worker.transcript_seen
 where state in ('pending_lead', 'waiting_qualification')
   and hubspot_id = any(%s)
 order by first_seen_at, call_id, transcript_id
"""


def recheck_leads(
    conn: psycopg.Connection,
    settings: PollerSettings | None = None,
    lead_ids: Iterable[str] = (),
    *,
    now: datetime | None = None,
    timeouts: Timeouts = DEFAULT_TIMEOUTS,
    beat: Callable[[], None] | None = None,
    batch_size: int = RECHECK_BATCH,
) -> PollReport:
    """Re-decide the open rows of the given leads at once, after their calls were written outside
    a facts run (sync.calls_refresh). By lead, not by call: a newly stored call over the
    qualifying length qualifies the lead, so its other waiting rows become jobs too. The same
    decision the poll makes. In batches of `batch_size` rows, each its own short transaction, with
    `beat` between them and after each `_WRITE_BATCH` rows decided; a batch that meets a lock
    conflict is tried once more, then skipped (`_run_batch`)."""
    settings = settings or PollerSettings()
    report = PollReport()
    leads = sorted({i for i in lead_ids if i})
    if not leads:
        return report
    with transaction(conn, timeouts):
        now = now or conn.execute("select now()").fetchone()[0]  # type: ignore[index]
        keys = [(r[0], r[1]) for r in conn.execute(_OPEN_KEYS_OF_LEADS, [leads]).fetchall()]
    step = batch_size if batch_size > 0 else max(1, len(keys))
    for i in range(0, len(keys), step):
        if beat is not None:
            beat()
        _run_batch(conn, timeouts, report, _batch_of(conn, now, settings, keys[i : i + step], beat),
                   "calls refresh re-check")  # fmt: skip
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
