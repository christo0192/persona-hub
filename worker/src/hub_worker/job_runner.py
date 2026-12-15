"""The job runner (design 7.9, 7.12): claims batches of one lead, fetches their text, runs the
analysis pipeline and turns every outcome into its queue action, in one transaction with the
results.

One `tick()` runs `slots` slots (2 by default) in parallel. Each slot has its own database
connection and repeats claim -> process until nothing is claimable, the process is stopping, or
the runner is aborted. `claim_batch` never gives two slots (or two worker processes) jobs of the
same lead at once.

Per batch:
- Jobs that cannot be analysed are settled first, without fetching anything: the call is not
  loaded (failed), it now points at a newer transcript (skipped), its lead is missing (failed) or
  removed (skipped), or the call belongs to another lead now (failed).
- The text comes through `text_fetch.TextFetcher`: from its in-memory cache, or one query
  bounded on both sides by the keys' own source call times, which with fetch-ahead also fetches
  the texts of the next waiting jobs for the cache (HUB_FETCH_AHEAD_CALLS, _MAX_CHARS, _TTL_S).
  Two slots never send the same query: one fetches, the other waits for it. Cache entries of a
  batch are dropped when it is settled, and all of them at stop.
  When the source cannot be reached, the jobs are delayed a little without counting an attempt.
  A fetch the BigQuery day account refuses is treated the same way: with the day's transcript
  allowance used up the jobs wait until it resets (00:00 IST, reason `bq_day_spent`); when the
  fetch would eat into the reserve kept for detect polls (HUB_BQ_POLL_RESERVE_BYTES), also until
  00:00 IST (`bq_poll_reserve`; the day account logs it once a day); while the account cannot be
  read or saved, a little (`bq_day_unsaved`).
  A transcript the source no longer returns is retried with the queue's backoff (then failed),
  never taken for "no transcript". A caption text the caption reader refused (hub_worker.captions:
  the source given to the runner is the reader) is settled before the pipeline: `captions_empty`
  as no transcript, `captions_error` retried, any other code skipped with the code (call
  not_eligible); while the captions are off a caption job is delayed a day without an attempt.
- While the model runs, a heartbeat on its own connection extends the leases every 60 seconds.
- Outcomes: ready -> done; no transcript -> skipped, call no_transcript; not eligible -> skipped,
  call not_eligible; masking refused -> failed with the reason, nothing sent; failed -> failed;
  retry -> back to the queue with the backoff (a rejected batch section is retried alone);
  pause (usage limit, login, CLI missing) -> the job is delayed and all claiming stops for 30
  minutes, doubling on each pause in a row up to 4 hours; after a pause, one call at a time
  probes until a model run gets through.
- The weekly limit floor (model_limit): while its guard holds (the floor is reached, or no valid
  limit reading), no slot claims anything, so nothing is fetched or counted. A batch the guard
  holds inside its model run (a reading taken just then found the floor) is delayed until the
  hold ends, without counting an attempt and without the usage-limit pause, so the admin's
  "Resume queue" cannot start model calls under the floor.
- When the batch's leases were lost meanwhile, nothing is written and the jobs still held are
  handed back.
- `abort()` (the drain time is over) ends the running model processes; the slots then write
  nothing and leave their jobs to lease expiry.
- The hand-off (optional, `handoff`): after a batch is settled, the masked text of its calls is
  offered to the lead chat's transcript store (chat.handoff). Anything it raises is caught and
  logged in one line: it never changes a job's outcome, its lease or the queue. Without it the
  runner does exactly what it did before.

Logs carry keyed references and counts only.
"""

from __future__ import annotations

import os
import threading
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

import psycopg

from hub_worker.analysis.pipeline import Deps, PipelineError, analyse_batch
from hub_worker.analysis.rows import WriteSet
from hub_worker.analysis.types import CallOutcome, CallToAnalyse, Outcome, PipelineResult
from hub_worker.captions.convert import EMPTY as CAPTIONS_EMPTY
from hub_worker.captions.convert import ERROR as CAPTIONS_ERROR
from hub_worker.captions.convert import OFF as CAPTIONS_OFF
from hub_worker.config import Settings, _float, _int
from hub_worker.db import queue, results
from hub_worker.db.queue import DEFAULT_RETRY_DELAYS_S, Batch, Job
from hub_worker.db.results import LeaseLost, QueuePolicy
from hub_worker.logs import get_logger, ref
from hub_worker.model_limit import RETRY_FIRST_S, Hold
from hub_worker.model_runner import RunStatus
from hub_worker.sources.bq_runner import DayAccountUnavailable, PollReserveRefusal, TotalBytesCapExceeded
from hub_worker.sources.transcripts import TranscriptSource
from hub_worker.sync.poller import transcript_keys
from hub_worker.text_fetch import AheadSettings, TextFetcher

log = get_logger(__name__)

# caption jobs while HUB_CAPTIONS_MODE is off wait this long, without an attempt counted
CAPTIONS_OFF_DELAY_S = 86_400.0


class Abortable(Protocol):
    def terminate_all(self) -> int: ...


class Holding(Protocol):
    def holding(self, now: float | None = None) -> Hold | None: ...


@dataclass(frozen=True)
class RunnerSettings:
    slots: int = 2  # design 7.12: two job slots
    max_calls: int = 3  # design 7.9: up to 3 calls of one lead per batch
    lease_s: float = 300.0  # design 7.12: lease of 5 minutes
    heartbeat_s: float = 60.0  # design 7.12: extended every 60 seconds while the model runs
    pause_base_s: float = 1800.0  # design 7.9: pause 30 minutes on a usage limit
    pause_max_s: float = 14400.0  # doubled on each failed probe, up to 4 hours
    fetch_retry_s: float = 120.0  # transcript source unreachable: try again soon, no attempt counted
    qualify_ms: int = 300_000
    max_attempts: int = 3
    retry_delays_s: tuple[float, ...] = DEFAULT_RETRY_DELAYS_S
    # fetch-ahead (text_fetch): calls of further waiting jobs per query (0: off), the cache's
    # character cap and how long an entry is kept
    ahead_calls: int = 400
    ahead_max_chars: int = 20_000_000
    ahead_ttl_s: float = 10_800.0

    @property
    def policy(self) -> QueuePolicy:
        return QueuePolicy(self.max_attempts, self.retry_delays_s)

    @property
    def ahead(self) -> AheadSettings:
        return AheadSettings(
            calls=self.ahead_calls,
            max_chars=self.ahead_max_chars,
            ttl_s=self.ahead_ttl_s,
            wait_s=max(1.0, self.lease_s / 2),
        )


def load_runner_settings(
    settings: Settings, *, lease_s: float, qualify_ms: int, env: Mapping[str, str] | None = None
) -> RunnerSettings:
    env = os.environ if env is None else env
    return RunnerSettings(
        slots=_int(env, "HUB_JOB_SLOTS", 2, 1, 4),
        max_calls=settings.batch_max_calls,
        lease_s=lease_s,
        heartbeat_s=_float(env, "HUB_JOB_HEARTBEAT_S", 60.0, 1.0, 600.0),
        pause_base_s=_float(env, "HUB_PAUSE_BASE_S", 1800.0, 60.0, 86400.0),
        pause_max_s=_float(env, "HUB_PAUSE_MAX_S", 14400.0, 60.0, 86400.0),
        fetch_retry_s=_float(env, "HUB_FETCH_RETRY_S", 120.0, 1.0, 3600.0),
        qualify_ms=qualify_ms,
        max_attempts=settings.analysis_max_attempts,
        ahead_calls=_int(env, "HUB_FETCH_AHEAD_CALLS", 400, 0, 2000),
        ahead_max_chars=_int(env, "HUB_FETCH_AHEAD_MAX_CHARS", 20_000_000, 1_000_000, 200_000_000),
        ahead_ttl_s=_float(env, "HUB_FETCH_AHEAD_TTL_S", 10_800.0, 60.0, 86_400.0),
    )


def utc_now() -> datetime:
    return datetime.now(UTC)


class _Heartbeat:
    """Extends the batch's leases every `every_s` seconds on its own connection while the model
    runs, and beats the loop's heartbeat with it."""

    def __init__(
        self,
        connect: Callable[[], psycopg.Connection],
        batch: Batch,
        lease_s: float,
        every_s: float,
        beat: Callable[[], None],
    ) -> None:
        self._connect = connect
        self._batch = batch
        self._lease_s = lease_s
        self._every_s = every_s
        self._beat = beat
        self._stop = threading.Event()
        self.lost = threading.Event()
        self.extended = 0
        self._thread = threading.Thread(target=self._run, name="lease-heartbeat", daemon=True)

    def __enter__(self) -> _Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=30)

    def _run(self) -> None:
        conn: psycopg.Connection | None = None
        try:
            while not self._stop.wait(self._every_s):
                try:
                    if conn is None or conn.closed:
                        conn = self._connect()
                    held = queue.heartbeat(conn, self._batch, lease_s=self._lease_s)
                    self.extended += 1
                    self._beat()
                    if held < len(self._batch.jobs):
                        self.lost.set()
                        log.warning("batch lost a lease while the model ran; its results will not be written")
                except Exception:
                    log.error("lease heartbeat failed; trying again at the next beat", exc_info=True)
                    if conn is not None:
                        conn.close()
                    conn = None
        finally:
            if conn is not None:
                conn.close()


@dataclass
class TickReport:
    batches: int = 0
    actions: Counter[str] = field(default_factory=Counter)
    text_cache_hits: int = 0  # batch texts served from the fetch-ahead cache during the tick


class JobRunner:
    def __init__(
        self,
        connect: Callable[[], psycopg.Connection],
        source: TranscriptSource,
        deps: Callable[[], Deps],
        settings: RunnerSettings | None = None,
        *,
        worker_id: str | None = None,
        model: Abortable | None = None,
        clock: Callable[[], datetime] = utc_now,
        guard: Holding | None = None,
        texts: TextFetcher | None = None,
        handoff: Callable[[psycopg.Connection, PipelineResult], None] | None = None,
    ) -> None:
        self._connect = connect
        self._source = source
        self._deps = deps
        self.settings = settings or RunnerSettings()
        self.worker_id = worker_id or queue.make_worker_id()
        self._model = model
        self._clock = clock
        self._guard = guard  # the weekly limit floor (model_limit); None: off
        self._lock = threading.Lock()
        self._aborted = threading.Event()
        self._pause_level = 0
        self._probing = False
        # the texts: bounded queries, fetch-ahead and the in-memory cache, shared by the slots
        self.texts = texts or TextFetcher(source, self.settings.ahead, clock=clock)
        # the lead chat's transcript store takes the batch's masked texts after the settle
        self._handoff = handoff

    # ------------------------------------------------------------ state shared by the slots
    @property
    def aborted(self) -> bool:
        return self._aborted.is_set()

    @property
    def probing(self) -> bool:
        with self._lock:
            return self._probing

    def abort(self) -> None:
        """The process must stop now: end the model processes and write nothing more. Jobs in
        flight stay running and come back through lease expiry."""
        self._aborted.set()
        self.texts.clear()
        if self._model is not None:
            self._model.terminate_all()

    def close(self) -> None:
        """At stop: drop every cached text."""
        self.texts.clear()

    def _pause_until(self) -> datetime:
        with self._lock:
            self._pause_level += 1
            self._probing = True
            seconds = min(
                self.settings.pause_base_s * 2 ** (self._pause_level - 1), self.settings.pause_max_s
            )
        return self._clock() + timedelta(seconds=seconds)

    def held(self) -> Hold | None:
        """The weekly limit floor's current hold, without taking a reading (None: off or none)."""
        return self._guard.holding() if self._guard is not None else None

    def _held_until(self) -> datetime:
        hold = self.held()
        if hold is not None:
            return datetime.fromtimestamp(hold.until, UTC)
        return self._clock() + timedelta(seconds=RETRY_FIRST_S)

    def _model_got_through(self) -> None:
        with self._lock:
            self._pause_level = 0
            self._probing = False

    # ------------------------------------------------------------ the loop body
    def tick(
        self, stopping: Callable[[], bool] = lambda: False, beat: Callable[[], None] = lambda: None
    ) -> TickReport:
        """Work the queue with every slot until nothing is claimable or the process stops."""
        report = TickReport()
        self.texts.expire()
        hits_before = self.texts.counts.hits
        threads = [
            threading.Thread(
                target=self._slot, args=(i, stopping, beat, report), name=f"job-slot-{i}", daemon=True
            )
            for i in range(self.settings.slots)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        report.text_cache_hits = self.texts.counts.hits - hits_before
        if stopping() or self.aborted:
            self.texts.clear()  # the process stops: no text is kept
        return report

    def _slot(
        self, slot: int, stopping: Callable[[], bool], beat: Callable[[], None], report: TickReport
    ) -> None:
        conn: psycopg.Connection | None = None
        try:
            conn = self._connect()
            while not stopping() and not self.aborted:
                if self.held() is not None:
                    return  # the weekly limit floor holds: claim nothing (the jobs just wait)
                probing = self.probing
                if probing and slot != 0:
                    return  # after a pause one call at a time probes, on slot 0
                batch = queue.claim_batch(
                    conn,
                    self.worker_id,
                    max_calls=1 if probing else self.settings.max_calls,
                    lease_s=self.settings.lease_s,
                )
                if batch is None:
                    return
                try:
                    actions = self.process(conn, batch, beat)
                except Exception:
                    # counted as an attempt, so a batch that always breaks the runner ends as failed
                    # (visible) instead of being claimed again for ever
                    log.error("batch failed in the runner; its calls are retried later", exc_info=True)
                    if not self.aborted:
                        try:
                            results.fail_batch(conn, batch, "runner_error", self.settings.policy)
                        except Exception:
                            log.error("could not settle the jobs; lease expiry will", exc_info=True)
                    return
                with self._lock:
                    report.batches += 1
                    report.actions.update(actions)
                beat()
        except Exception:
            log.error("job slot %d stopped on an error", slot, exc_info=True)
        finally:
            if conn is not None:
                conn.close()

    # ------------------------------------------------------------ one batch
    def _outcome(self, job: Job, outcome: Outcome, reason: str) -> CallOutcome:
        return CallOutcome(job.call_id, job.transcript_id, outcome, reason)

    def _retry(self, job: Job, reason: str) -> CallOutcome:
        if job.attempts + 1 >= self.settings.max_attempts:
            return self._outcome(job, Outcome.FAILED, reason)
        return self._outcome(job, Outcome.RETRY, reason)

    def _refused(self, job: Job, code: str) -> CallOutcome:
        """The outcome of a caption text the reader refused: no text at all is no transcript; a
        failure inside the conversion is retried; any other code is read but not analysed (skipped
        with the code, call not_eligible; `--requeue` can put it back)."""
        if code == CAPTIONS_EMPTY:
            return self._outcome(job, Outcome.NO_TRANSCRIPT, code)
        if code == CAPTIONS_ERROR:
            return self._retry(job, code)
        if code.startswith("captions_"):
            return self._outcome(job, Outcome.NOT_ELIGIBLE, code)
        return self._outcome(job, Outcome.FAILED, "transcript_refused")

    def _settle(
        self,
        conn: psycopg.Connection,
        batch: Batch,
        outcomes: dict[str, CallOutcome],
        lead_id: str,
        write_set: WriteSet | None = None,
        pause_until: datetime | None = None,
        pause_queue: bool = True,
    ) -> Counter[str]:
        """Apply the outcomes of the jobs in `outcomes` (and the write set) in one transaction."""
        jobs = tuple(j for j in batch.jobs if j.call_id in outcomes)
        if not jobs:
            return Counter()
        part = Batch(batch.batch_id, batch.worker_id, jobs)
        try:
            applied = results.apply_batch(
                conn,
                part,
                write_set or WriteSet(lead_id),
                [outcomes[j.call_id] for j in jobs],
                policy=self.settings.policy,
                pause_until=pause_until,
                pause_queue=pause_queue,
            )
        except LeaseLost:
            log.warning("batch lost its lease before writing; nothing was written")
            results.release_batch(conn, part)
            return Counter({"lease_lost": len(jobs)})
        return applied.actions

    def process(
        self, conn: psycopg.Connection, batch: Batch, beat: Callable[[], None] = lambda: None
    ) -> Counter[str]:
        """Analyse one claimed batch and settle every job of it. Returns the queue actions taken.
        Afterwards (settled, or not) no cached text of the batch's calls is kept."""
        try:
            return self._process(conn, batch, beat)
        finally:
            self.texts.drop((j.call_id, j.transcript_id) for j in batch.jobs)

    def _process(self, conn: psycopg.Connection, batch: Batch, beat: Callable[[], None]) -> Counter[str]:
        calls = results.load_batch_calls(conn, batch)
        lead_id = next((j.lead_id for j in batch.jobs if j.lead_id), None)
        if lead_id is None:
            lead_id = next((c.lead_id for c in calls.values()), None)
        lead = results.load_lead_facts(conn, lead_id) if lead_id else None

        settled: dict[str, CallOutcome] = {}
        eligible: list[Job] = []
        for job in batch.jobs:
            c = calls.get(job.call_id)
            if c is None:
                settled[job.call_id] = self._outcome(job, Outcome.FAILED, "call_not_loaded")
            elif c.transcript_id != job.transcript_id:
                settled[job.call_id] = self._outcome(job, Outcome.SKIPPED, "superseded_by_newer_transcript")
            elif lead is None or lead_id is None:
                settled[job.call_id] = self._outcome(job, Outcome.FAILED, "lead_not_loaded")
            elif c.lead_id != lead_id:
                settled[job.call_id] = self._outcome(job, Outcome.FAILED, "call_lead_mismatch")
            elif lead.removed:
                settled[job.call_id] = self._outcome(job, Outcome.SKIPPED, "lead_removed")
            else:
                eligible.append(job)
        if not eligible:
            return self._settle(conn, batch, settled, lead_id or "unknown")
        assert lead_id is not None

        # ---- the text: cached, or one query bounded on both sides by the keys' source call times
        keys = {k.call_id: k for k in transcript_keys(conn, eligible)}
        fetchable = []
        for job in eligible:
            k = keys.get(job.call_id)
            if k is None or k.transcript_id != job.transcript_id:
                settled[job.call_id] = self._outcome(job, Outcome.FAILED, "transcript_key_missing")
            elif k.source_call_at is None:
                settled[job.call_id] = self._outcome(job, Outcome.FAILED, "transcript_unbounded")
            else:
                fetchable.append(job)
        texts = {}
        if fetchable:
            try:
                wanted = [keys[j.call_id] for j in fetchable]
                # no fetch-ahead while one call at a time probes after a pause (texts would wait)
                texts = self.texts.get(conn, wanted, ahead=not self.probing)
            except Exception as exc:
                until = self._clock() + timedelta(seconds=self.settings.fetch_retry_s)
                reason = "transcript_source_unavailable"
                if isinstance(exc, PollReserveRefusal):
                    # the rest of the day's allowance is the detect polls' reserve: wait for the
                    # reset, no attempt (the day account logs this once a day)
                    reason = "bq_poll_reserve"
                    if exc.resets_at is not None:
                        until = max(until, exc.resets_at)
                elif isinstance(exc, TotalBytesCapExceeded):
                    # the day's transcript allowance is used up: wait for it to reset, no attempt
                    reason = "bq_day_spent"
                    if exc.resets_at is not None:
                        until = max(until, exc.resets_at)
                    log.warning("transcript fetch refused: the day's BigQuery transcript allowance is used "
                                "up; the batch's calls wait until %s", until.isoformat())  # fmt: skip
                elif isinstance(exc, DayAccountUnavailable):
                    reason = "bq_day_unsaved"
                    log.warning("transcript fetch refused: the BigQuery day account cannot be read or saved; "
                                "the batch's calls wait a little")  # fmt: skip
                else:
                    log.error("transcript source failed; the batch's calls wait a little", exc_info=True)
                results.delay_batch(conn, batch, fetchable, until, reason)
                actions = self._settle(conn, batch, settled, lead_id)
                actions["source_delayed"] += len(fetchable)
                return actions

        to_analyse: list[CallToAnalyse] = []
        waiting: list[Job] = []  # caption jobs while the captions are off: delayed, no attempt
        for job in fetchable:
            found = texts.get((job.call_id, job.transcript_id))
            if found is None:
                settled[job.call_id] = self._retry(job, "transcript_text_missing")
                continue
            if found.refused is not None:
                # a caption text the reader would not hand on (hub_worker.captions): settled here,
                # before the pipeline; nothing of it was masked or sent
                if found.refused == CAPTIONS_OFF:
                    waiting.append(job)
                else:
                    settled[job.call_id] = self._refused(job, found.refused)
                continue
            c = calls[job.call_id]
            to_analyse.append(
                CallToAnalyse(
                    call_id=job.call_id,
                    transcript_id=job.transcript_id,
                    started_at=c.started_at,
                    transcript_text=found.text,
                    duration_ms=c.duration_ms,
                    call_no=c.call_no,
                    attempts=job.attempts,
                    analysis_version=c.analysis_version,
                    transcript_seen_at=c.transcript_seen_at,
                )
            )
        if waiting:
            until = self._clock() + timedelta(seconds=CAPTIONS_OFF_DELAY_S)
            results.delay_batch(conn, batch, waiting, until, CAPTIONS_OFF)
        if not to_analyse:
            actions = self._settle(conn, batch, settled, lead_id)
            if waiting:
                actions["captions_off"] += len(waiting)
            return actions

        # ---- the model, with the leases kept alive
        state = results.load_lead_state(conn, lead_id, qualify_ms=self.settings.qualify_ms)
        deps = self._deps()
        delayed = {j.call_id for j in waiting}
        held = Batch(
            batch.batch_id,
            batch.worker_id,
            tuple(j for j in batch.jobs if j.call_id not in settled and j.call_id not in delayed),
        )
        with _Heartbeat(self._connect, held, self.settings.lease_s, self.settings.heartbeat_s, beat) as hb:
            try:
                result = analyse_batch(to_analyse, state, deps)
            except PipelineError:
                log.error("analysis failed for %s; its calls are retried", ref("lead", lead_id))
                result = None
        if self.aborted:
            return Counter({"abandoned": len(batch.jobs)})
        if hb.lost.is_set():
            results.release_batch(conn, batch)
            return Counter({"lease_lost": len(batch.jobs)})

        pause_until = None
        pause_queue = True
        write_set = None
        if result is None:
            for c in to_analyse:
                job = next(j for j in batch.jobs if j.call_id == c.call_id)
                settled[c.call_id] = self._retry(job, "pipeline_error")
        else:
            for o in result.outcomes:
                settled[o.call_id] = o
            write_set = result.write_set
            if result.pause == RunStatus.HELD.value:
                # the weekly limit floor: these calls wait for it, nothing else pauses
                pause_until, pause_queue = self._held_until(), False
                log.warning("model calls held by the weekly limit floor; the batch's calls wait until %s",
                            pause_until.isoformat())  # fmt: skip
            elif result.pause is not None:
                pause_until = self._pause_until()
                log.warning("model capacity paused (%s) until %s", result.pause, pause_until.isoformat())
            elif result.model_run is not None:
                self._model_got_through()
        actions = self._settle(conn, batch, settled, lead_id, write_set, pause_until, pause_queue)
        if self._handoff is not None and result is not None and result.masked:
            try:
                self._handoff(conn, result)
            except Exception as exc:
                log.warning(
                    "chat hand-off failed (%s); the batch stays settled as it was", type(exc).__name__
                )
        return actions
