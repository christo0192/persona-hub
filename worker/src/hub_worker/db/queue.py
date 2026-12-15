"""The analysis job queue (design 7.9, 7.12), on `private.analysis_job` through `worker.analysis_job`.

States: queued -> running -> done | queued (retry) | delayed (capacity pause) | failed | skipped.

- `claim_batch` takes up to `max_calls` claimable jobs of ONE lead with FOR UPDATE SKIP LOCKED,
  sets them running with `worker_id`, a `batch_id` and `lease_until = now() + lease`. A lead
  that already has a running job is not claimed again, and a transaction-scoped advisory lock
  on the lead id closes the race between two claims of the same lead, so two batches of one
  lead never run at once. A caption job (hub_worker.captions, a synthetic transcript id) is
  claimed alone, like a `retry_alone` one, so a prompt holds at most one long caption call.
- Every later write for a job (heartbeat, complete, fail, delay, release, skip) is fenced on
  state = running, worker_id and batch_id. A worker whose lease expired and was reclaimed can
  no longer change the job.
- `reclaim_expired` returns running jobs whose lease passed to queued with attempts + 1, and
  marks them failed once attempts reach the limit (default 3).
- The pause flag `private.app_flag` `codex_paused_until` stops all claiming until it passes.
- `private.call.analysis_state` follows the job: analysing when queued, ready when done,
  failed when the job fails for good. It changes only while the call still points at the
  job's transcript, so a superseded transcript never overwrites the state of a newer one.

Every function takes a connection. On an idle autocommit connection it runs in its own
transaction; inside an open transaction (`hub_worker.db.transaction`) it joins that one, so the
analysis job can complete a job in the same transaction that writes its results.
"""

from __future__ import annotations

import os
import secrets
import socket
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from hub_worker.captions.ids import is_caption_id
from hub_worker.db.bookkeeping import safe_error
from hub_worker.db.connection import DEFAULT_TIMEOUTS, Timeouts, transaction
from hub_worker.logs import get_logger
from hub_worker.sources.transcripts import TranscriptKey

log = get_logger(__name__)

PAUSE_FLAG = "codex_paused_until"
DEFAULT_LEASE_S = 300.0
DEFAULT_MAX_ATTEMPTS = 3
# design 7.9: ordinary failures retry at 1, 4 and 15 minutes
DEFAULT_RETRY_DELAYS_S = (60.0, 240.0, 900.0)
# advisory lock class for "a claim of this lead is in progress" (first half of the two-key form)
_LEAD_CLAIM_LOCK_CLASS = 0x4842

PRIORITY_RECENT_LONG = 1  # call over 5 minutes that ended in the last 24 hours (gets a card)
PRIORITY_RECENT = 2  # any other call from the last 24 hours
PRIORITY_BACKLOG = 3  # older backlog


@dataclass(frozen=True)
class Job:
    call_id: str
    transcript_id: str
    lead_id: str | None
    priority: int
    attempts: int
    call_started_at: datetime | None


@dataclass(frozen=True)
class Batch:
    batch_id: str
    worker_id: str
    jobs: tuple[Job, ...]


@dataclass(frozen=True)
class ReclaimReport:
    requeued: int
    failed: int


def make_worker_id() -> str:
    host = "".join(c for c in socket.gethostname() if c.isalnum() or c in "-_.")[:40] or "host"
    return f"{host}:{os.getpid()}:{secrets.token_hex(4)}"


def priority_for(
    call_started_at: datetime,
    duration_ms: int | None,
    now: datetime,
    *,
    long_call_ms: int = 300_000,
    recent: timedelta = timedelta(hours=24),
) -> int:
    """Design 7.9 (H3): P1 calls over 5 minutes that ended in the last 24 hours; P2 other calls
    from the last 24 hours; P3 the older backlog."""
    ended = call_started_at + timedelta(milliseconds=duration_ms or 0)
    if ended >= now - recent:
        return PRIORITY_RECENT_LONG if (duration_ms or 0) > long_call_ms else PRIORITY_RECENT
    return PRIORITY_BACKLOG


@contextmanager
def unit_of_work(conn: psycopg.Connection, timeouts: Timeouts = DEFAULT_TIMEOUTS) -> Iterator[None]:
    """Its own transaction on an idle connection; the caller's transaction otherwise."""
    status = conn.info.transaction_status
    if status == TransactionStatus.IDLE:
        with transaction(conn, timeouts):
            yield
    elif status == TransactionStatus.INTRANS:
        yield
    else:
        raise RuntimeError(f"connection is not usable for a unit of work (status {status.name})")


# ---------------------------------------------------------------------------
# Enqueue (called by the transcript poller)
# ---------------------------------------------------------------------------


def enqueue(
    conn: psycopg.Connection,
    *,
    call_id: str,
    transcript_id: str,
    lead_id: str | None,
    priority: int,
) -> bool:
    """Create the job for (call_id, transcript_id) once. Queued or delayed jobs of an older
    transcript of the same call are skipped as superseded, and the call is marked analysing.
    Returns False when the job already existed (nothing is changed then)."""
    if priority not in (PRIORITY_RECENT_LONG, PRIORITY_RECENT, PRIORITY_BACKLOG):
        raise ValueError(f"priority must be 1, 2 or 3, got {priority!r}")
    with unit_of_work(conn):
        created = conn.execute(
            """insert into worker.analysis_job
                      (call_id, transcript_id, lead_id, priority, state, next_attempt_at)
               values (%s, %s, %s, %s, 'queued', now())
               on conflict (call_id, transcript_id) do nothing
               returning 1""",
            [call_id, transcript_id, lead_id, priority],
        ).fetchone()
        if created is None:
            return False
        conn.execute(
            """update worker.analysis_job
                  set state = 'skipped', finished_at = now(), last_error = 'superseded by a newer transcript'
                where call_id = %s and transcript_id <> %s and state in ('queued', 'delayed')""",
            [call_id, transcript_id],
        )
        conn.execute(
            """update worker.call
                  set transcript_id = %s, transcript_source = 'bq_transcript',
                      analysis_state = 'analysing', state_changed_at = now()
                where call_id = %s
                  and (transcript_id is distinct from %s or analysis_state <> 'analysing')""",
            [transcript_id, call_id, transcript_id],
        )
        return True


# ---------------------------------------------------------------------------
# Pause flag (design 7.9)
# ---------------------------------------------------------------------------


def _parse_pause(value: object) -> tuple[bool, datetime | None]:
    """(is_set, until). A value that is not a timestamp string counts as set with no end, so a
    damaged flag stops claiming instead of being ignored."""
    if value is None:
        return False, None
    if isinstance(value, str):
        try:
            until = datetime.fromisoformat(value)
        except ValueError:
            return True, None
        if until.tzinfo is None:
            return True, None
        return True, until
    return True, None


def paused_until(conn: psycopg.Connection) -> tuple[bool, datetime | None]:
    """(paused now, until). `until` is None when paused by a value that is not a timestamp."""
    with unit_of_work(conn):
        row = conn.execute(
            "select now(), (select f.value from worker.app_flag f where f.name = %s)", [PAUSE_FLAG]
        ).fetchone()
    assert row is not None
    now, value = row
    is_set, until = _parse_pause(value)
    if not is_set:
        return False, None
    if until is None:
        return True, None
    return until > now, until


def pause_claims(conn: psycopg.Connection, until: datetime, *, delay_queued: bool = True) -> int:
    """Stop claiming until `until`; by default also mark every queued job delayed until then.
    Returns the number of jobs delayed."""
    if until.tzinfo is None:
        raise ValueError("until must carry its UTC offset")
    with unit_of_work(conn):
        conn.execute(
            """insert into worker.app_flag as f (name, value, updated_at) values (%s, %s, now())
               on conflict (name) do update set value = excluded.value, updated_at = excluded.updated_at""",
            [PAUSE_FLAG, Jsonb(until.isoformat())],
        )
        if not delay_queued:
            return 0
        cur = conn.execute(
            """update worker.analysis_job
                  set state = 'delayed', next_attempt_at = greatest(next_attempt_at, %s)
                where state = 'queued'""",
            [until],
        )
        return cur.rowcount


def resume_claims(conn: psycopg.Connection, *, release_delayed: bool = True) -> int:
    """Clear the pause; by default make delayed jobs claimable now. Returns jobs released."""
    with unit_of_work(conn):
        conn.execute(
            """insert into worker.app_flag as f (name, value, updated_at) values (%s, 'null'::jsonb, now())
               on conflict (name) do update set value = excluded.value, updated_at = excluded.updated_at""",
            [PAUSE_FLAG],
        )
        if not release_delayed:
            return 0
        cur = conn.execute(
            """update worker.analysis_job set state = 'queued', next_attempt_at = now()
                where state = 'delayed'""",
        )
        return cur.rowcount


# ---------------------------------------------------------------------------
# Claim, heartbeat, finish
# ---------------------------------------------------------------------------

# The order in which jobs are handed out (also the order fetch-ahead reads them in).
CLAIM_ORDER = "j.priority, j.next_attempt_at, j.created_at, j.call_id, j.transcript_id"

_CANDIDATES = f"""
select j.call_id, j.transcript_id, j.lead_id, j.retry_alone
  from worker.analysis_job j
 where j.state in ('queued', 'delayed')
   and j.next_attempt_at <= now()
   and (j.lead_id is null or not exists (
         select 1 from worker.analysis_job r where r.lead_id = j.lead_id and r.state = 'running'))
 order by {CLAIM_ORDER}
 limit %s
 for update skip locked
"""

# Fetch-ahead (job_runner): the transcript keys of the next jobs the queue would hand out, in the
# claim order, read WITHOUT locking or claiming anything. The states and the time filter are the
# claim's own (queued or delayed, due now): a running job is already some slot's batch, a done,
# failed or skipped one is never handed out again, and a job due later (a capacity pause, a
# refused fetch waiting for midnight, a retry backoff) may wait hours, longer than a cached text
# is worth keeping. Unlike the claim it does not skip leads that have a running batch: their
# other jobs come next once that batch ends. Keys without a lead id or a source call time are left
# out (a fetch cannot use them).
_WAITING_KEYS = f"""
select j.call_id, j.transcript_id, s.hubspot_id, s.source_call_at
  from worker.analysis_job j
  join worker.transcript_seen s on s.call_id = j.call_id and s.transcript_id = j.transcript_id
 where j.state in ('queued', 'delayed')
   and j.next_attempt_at <= now()
   and s.hubspot_id is not null
   and s.source_call_at is not null
 order by {CLAIM_ORDER}
 limit %s
"""

_SAME_LEAD = """
select j.call_id, j.transcript_id
  from worker.analysis_job j
 where j.lead_id = %s
   and j.state in ('queued', 'delayed')
   and j.next_attempt_at <= now()
   and j.call_id <> %s
   and not j.retry_alone
 order by j.priority, j.next_attempt_at, j.created_at, j.call_id, j.transcript_id
 limit %s
 for update skip locked
"""

_MARK_RUNNING = """
update worker.analysis_job j
   set state = 'running', worker_id = %s, batch_id = %s,
       lease_until = now() + make_interval(secs => %s),
       started_at = now(), finished_at = null
 where (j.call_id, j.transcript_id) in (select u.c, u.t from unnest(%s::text[], %s::text[]) as u (c, t))
returning j.call_id, j.transcript_id, j.lead_id, j.priority, j.attempts
"""


def claim_batch(
    conn: psycopg.Connection,
    worker_id: str,
    *,
    max_calls: int = 3,
    lease_s: float = DEFAULT_LEASE_S,
    scan: int = 10,
) -> Batch | None:
    """Claim up to `max_calls` jobs of one lead, highest priority first. None when paused or
    when nothing is claimable."""
    if not 1 <= max_calls <= 3:
        raise ValueError("max_calls must be 1 to 3 (design 7.9)")
    if not worker_id or len(worker_id) > 100:
        raise ValueError("worker_id must be 1 to 100 characters")
    with unit_of_work(conn):
        now, flag = conn.execute(
            "select now(), (select f.value from worker.app_flag f where f.name = %s)", [PAUSE_FLAG]
        ).fetchone()  # type: ignore[misc]
        is_set, until = _parse_pause(flag)
        if is_set and (until is None or until > now):
            return None

        chosen: tuple[str, str, str | None] | None = None
        alone = False
        for call_id, transcript_id, lead_id, retry_alone in conn.execute(_CANDIDATES, [scan]).fetchall():
            # a caption call (hub_worker.captions) is long: it runs alone, like a retry_alone job
            alone = bool(retry_alone) or is_caption_id(transcript_id)
            if lead_id is None:
                chosen = (call_id, transcript_id, None)
                break
            got = conn.execute(
                "select pg_try_advisory_xact_lock(%s, hashtext(%s))", [_LEAD_CLAIM_LOCK_CLASS, lead_id]
            ).fetchone()
            if not got or not got[0]:
                continue  # another worker is claiming this lead right now
            # A claim that committed after the candidate scan started is visible to this new
            # statement, because that claim held the lead's lock until it committed.
            busy = conn.execute(
                "select exists (select 1 from worker.analysis_job r"
                " where r.lead_id = %s and r.state = 'running')",
                [lead_id],
            ).fetchone()
            if busy and busy[0]:
                continue
            chosen = (call_id, transcript_id, lead_id)
            break
        if chosen is None:
            return None

        keys = [(chosen[0], chosen[1])]
        # a job flagged retry_alone runs in a batch of its own, and never joins another batch; so
        # does a caption job, so a prompt holds at most one caption call
        if chosen[2] is not None and max_calls > 1 and not alone:
            seen_calls = {chosen[0]}
            for call_id, transcript_id in conn.execute(
                _SAME_LEAD, [chosen[2], chosen[0], max_calls * 2]
            ).fetchall():
                if call_id in seen_calls or is_caption_id(transcript_id):
                    continue
                seen_calls.add(call_id)
                keys.append((call_id, transcript_id))
                if len(keys) == max_calls:
                    break

        batch_id = secrets.token_hex(8)
        rows = conn.execute(
            _MARK_RUNNING,
            [worker_id, batch_id, float(lease_s), [k[0] for k in keys], [k[1] for k in keys]],
        ).fetchall()
        started = dict(
            conn.execute(
                "select c.call_id, c.started_at from worker.call c where c.call_id = any(%s)",
                [[k[0] for k in keys]],
            ).fetchall()
        )
    order = {k: i for i, k in enumerate(keys)}
    jobs = sorted(
        (Job(r[0], r[1], r[2], int(r[3]), int(r[4]), started.get(r[0])) for r in rows),
        key=lambda j: order[(j.call_id, j.transcript_id)],
    )
    return Batch(batch_id, worker_id, tuple(jobs))


def waiting_transcript_keys(conn: psycopg.Connection, limit: int) -> list[TranscriptKey]:
    """Up to `limit` transcript keys of the jobs the queue would hand out next, in its claim
    order (`_WAITING_KEYS`). A plain read: nothing is locked, claimed or changed."""
    if limit <= 0:
        return []
    with unit_of_work(conn):
        rows = conn.execute(_WAITING_KEYS, [int(limit)]).fetchall()
    return [TranscriptKey(r[0], r[1], r[2], r[3]) for r in rows]


def _fence_args(batch: Batch, job: Job) -> list[str]:
    return [job.call_id, job.transcript_id, batch.worker_id, batch.batch_id]


def heartbeat(conn: psycopg.Connection, batch: Batch, *, lease_s: float = DEFAULT_LEASE_S) -> int:
    """Extend the lease of every job of the batch still held. Returns how many are still held;
    fewer than len(batch.jobs) means a lease was lost and that work must stop."""
    with unit_of_work(conn):
        cur = conn.execute(
            """update worker.analysis_job j
                  set lease_until = now() + make_interval(secs => %s)
                where j.state = 'running' and j.worker_id = %s and j.batch_id = %s
                  and (j.call_id, j.transcript_id) in
                      (select u.c, u.t from unnest(%s::text[], %s::text[]) as u (c, t))""",
            [
                float(lease_s),
                batch.worker_id,
                batch.batch_id,
                [j.call_id for j in batch.jobs],
                [j.transcript_id for j in batch.jobs],
            ],
        )
        return cur.rowcount


def _set_call_state(conn: psycopg.Connection, job: Job, state: str) -> None:
    conn.execute(
        """update worker.call set analysis_state = %s, state_changed_at = now()
            where call_id = %s and transcript_id = %s and analysis_state <> %s""",
        [state, job.call_id, job.transcript_id, state],
    )


def complete(conn: psycopg.Connection, batch: Batch, job: Job) -> bool:
    """Mark the job done and its call ready. False when the job is no longer held."""
    with unit_of_work(conn):
        row = conn.execute(
            """update worker.analysis_job
                   set state = 'done', finished_at = now(), lease_until = null, last_error = null
                 where call_id = %s and transcript_id = %s
                   and state = 'running' and worker_id = %s and batch_id = %s
                returning 1""",
            _fence_args(batch, job),
        ).fetchone()
        if row is None:
            return False
        _set_call_state(conn, job, "ready")
        return True


def fail(
    conn: psycopg.Connection,
    batch: Batch,
    job: Job,
    error: str,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retry_delays_s: Sequence[float] = DEFAULT_RETRY_DELAYS_S,
    retry_alone: bool = False,
) -> str | None:
    """Count a failed attempt. The job goes back to queued after the next retry delay, or to
    failed (and its call to failed) once attempts reach `max_attempts`. `retry_alone` makes the
    next attempt run in a batch of its own. Returns the new state, or None when the job is no
    longer held."""
    delays = [float(d) for d in retry_delays_s] or [0.0]
    with unit_of_work(conn):
        row = conn.execute(
            """update worker.analysis_job j
                   set attempts = j.attempts + 1,
                       state = case when j.attempts + 1 >= %s then 'failed' else 'queued' end,
                       next_attempt_at = now() + make_interval(
                         secs => (%s::float8[])[least(j.attempts + 1, cardinality(%s::float8[]))]),
                       finished_at = case when j.attempts + 1 >= %s then now() end,
                       lease_until = null, last_error = %s, retry_alone = %s
                 where call_id = %s and transcript_id = %s
                   and state = 'running' and worker_id = %s and batch_id = %s
                returning j.state""",
            [
                max_attempts,
                delays,
                delays,
                max_attempts,
                safe_error(error),
                bool(retry_alone),
                *_fence_args(batch, job),
            ],
        ).fetchone()
        if row is None:
            return None
        if row[0] == "failed":
            _set_call_state(conn, job, "failed")
        return str(row[0])


def delay(conn: psycopg.Connection, batch: Batch, job: Job, until: datetime, reason: str) -> bool:
    """Put the job back as delayed until `until` without counting an attempt (capacity pause)."""
    if until.tzinfo is None:
        raise ValueError("until must carry its UTC offset")
    with unit_of_work(conn):
        row = conn.execute(
            """update worker.analysis_job
                   set state = 'delayed', next_attempt_at = %s, lease_until = null, last_error = %s
                 where call_id = %s and transcript_id = %s
                   and state = 'running' and worker_id = %s and batch_id = %s
                returning 1""",
            [until, safe_error(reason), *_fence_args(batch, job)],
        ).fetchone()
        return row is not None


def release(conn: psycopg.Connection, batch: Batch, job: Job) -> bool:
    """Hand an unstarted or interrupted job back to the queue without counting an attempt (for
    a clean shutdown; a crash is covered by lease expiry instead)."""
    with unit_of_work(conn):
        row = conn.execute(
            """update worker.analysis_job
                   set state = 'queued', next_attempt_at = now(), lease_until = null
                 where call_id = %s and transcript_id = %s
                   and state = 'running' and worker_id = %s and batch_id = %s
                returning 1""",
            _fence_args(batch, job),
        ).fetchone()
        return row is not None


def skip(
    conn: psycopg.Connection,
    batch: Batch,
    job: Job,
    reason: str,
    *,
    call_state: str | None = None,
) -> bool:
    """Close the job without analysing it (for example a transcript under the minimum length).
    `call_state` optionally sets the call's analysis_state, e.g. 'no_transcript'."""
    if call_state is not None and call_state not in ("logged", "no_transcript", "not_eligible", "failed"):
        raise ValueError(f"call_state {call_state!r} is not a skip state")
    with unit_of_work(conn):
        row = conn.execute(
            """update worker.analysis_job
                   set state = 'skipped', finished_at = now(), lease_until = null, last_error = %s
                 where call_id = %s and transcript_id = %s
                   and state = 'running' and worker_id = %s and batch_id = %s
                returning 1""",
            [safe_error(reason), *_fence_args(batch, job)],
        ).fetchone()
        if row is None:
            return False
        if call_state is not None:
            _set_call_state(conn, job, call_state)
        return True


def reclaim_expired(conn: psycopg.Connection, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> ReclaimReport:
    """Return running jobs whose lease passed to queued with attempts + 1; after `max_attempts`
    they become failed and their calls failed. Rows another transaction is touching (a live
    heartbeat) are skipped, never waited for."""
    with unit_of_work(conn):
        rows = conn.execute(
            """update worker.analysis_job j
                  set attempts = j.attempts + 1,
                      state = case when j.attempts + 1 >= %s then 'failed' else 'queued' end,
                      next_attempt_at = now(),
                      finished_at = case when j.attempts + 1 >= %s then now() end,
                      lease_until = null, worker_id = null, batch_id = null,
                      last_error = 'lease expired: worker stopped or lost its connection'
                where (j.call_id, j.transcript_id) in (
                        select x.call_id, x.transcript_id from worker.analysis_job x
                         where x.state = 'running' and x.lease_until < now()
                         for update skip locked)
               returning j.call_id, j.transcript_id, j.lead_id, j.state""",
            [max_attempts, max_attempts],
        ).fetchall()
        failed = [r for r in rows if r[3] == "failed"]
        for call_id, transcript_id, lead_id, _ in failed:
            _set_call_state(conn, Job(call_id, transcript_id, lead_id, 0, 0, None), "failed")
    if rows:
        log.warning("reclaimed %d expired jobs (%d now failed)", len(rows), len(failed))
    return ReclaimReport(requeued=len(rows) - len(failed), failed=len(failed))
