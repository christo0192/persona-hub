"""The worker's loop bodies and nightly steps, wired to the database, the sources and the model
(design 7.12). `__main__` builds one `Service` and hands its loops to the scheduler.

Loops (the table of design 7.12):
- poller, every 5 minutes: detect transcripts and create jobs (sync.poller.poll);
- job_runner, continuous: two slots work the queue (job_runner.JobRunner);
- facts_sync, on the hour in working hours, and at once on start when the last good facts run is
  over 60 minutes old; transient failures are retried after 30 s, 2 min and 8 min (design 4.7);
  after each good run the poller re-checks its open rows and the masking roster is reloaded.
  With no facts source configured the loop says so once and stays healthy;
- codex_health, every 15 minutes: the model runner's health check (a real job that succeeded in
  the last 15 minutes counts; otherwise one tiny probe, only when the queue is idle); the result
  goes to sync_state (lane analysis, source codex_health) for the Ops page and alerts;
- lease_reclaimer, every minute, also outside working hours;
- monitor, every minute, also outside working hours: reads the conditions /healthz reports as
  warnings (facts age, the oldest waiting job, the model's pause and health record; see health).

Housekeeping (`--housekeeping`): the late transcript sweep (60 days), a re-check of open seen
rows, and the retention prune (worker.prune_retention). Statistics and exports stay placeholders.

Each body opens its own connection for the tick and closes it, so nothing depends on session state
on the pooled connection.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg

from hub_worker.analysis.pipeline import Deps
from hub_worker.config import Settings, _backoff
from hub_worker.db import bookkeeping, queue
from hub_worker.db.connection import Timeouts, connect_from, is_transient, transaction
from hub_worker.db.settings import DbSettings
from hub_worker.health import MonitorLimits, MonitorReading
from hub_worker.job_runner import JobRunner, load_runner_settings
from hub_worker.logs import get_logger
from hub_worker.masking import Masker, MaskWords, load_spacy
from hub_worker.model_runner import CodexRunner
from hub_worker.scheduler import Loop, LoopContext, WorkWindow, default_housekeeping, default_loops
from hub_worker.sources.bq_runner import is_transient_source_error
from hub_worker.sources.facts import FactsSource
from hub_worker.sources.transcripts import TranscriptSource
from hub_worker.status_map import StatusMap
from hub_worker.sync import poller
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.settings import load_facts_settings, load_poller_settings
from hub_worker.workdays import IST

log = get_logger(__name__)

LANES = ("facts", "analysis", "housekeeping")
FACTS_STALE_AFTER = timedelta(minutes=60)  # design 7.12


# What the monitor loop reads, through the worker's views: counts and times only.
_MONITOR_SQL = """
select now(),
       (select max(r.finished_at) from worker.sync_run r where r.lane = 'facts' and r.status = 'ok'),
       (select count(*) from worker.analysis_job j where j.state in ('queued', 'delayed')),
       (select min(j.created_at) from worker.analysis_job j where j.state in ('queued', 'delayed')),
       (select s.detail ->> 'status' from worker.sync_state s
         where s.lane = 'analysis' and s.source = 'codex_health'),
       (select s.updated_at from worker.sync_state s where s.lane = 'analysis' and s.source = 'codex_health')
"""


@dataclass(frozen=True)
class Sources:
    transcripts: TranscriptSource
    facts: FactsSource | None = None  # None: no facts source configured (the loop stays idle)


class MaskerCache:
    """The masker with the current advisor roster (people's names from the facts sync), rebuilt
    after each facts sync. The name model is loaded once."""

    def __init__(self, settings: Settings, connect: Callable[[], psycopg.Connection], nlp: Any | None,
                 ner_note: str) -> None:  # fmt: skip
        self._settings = settings
        self._connect = connect
        self._nlp = nlp
        self._note = ner_note
        self._lock = threading.Lock()
        self._masker: Masker | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._masker = None

    def get(self) -> Masker:
        with self._lock:
            if self._masker is None:
                with self._connect() as conn, transaction(conn):
                    names = [
                        n
                        for row in conn.execute("select name, pa_name from worker.person").fetchall()
                        for n in row
                        if n
                    ]
                self._masker = Masker(
                    MaskWords.load(self._settings.private_dir),
                    roster_names=names,
                    nlp=self._nlp,
                    ner_note=self._note,
                )
            return self._masker


class Service:
    def __init__(
        self,
        settings: Settings,
        db: DbSettings,
        sources: Sources,
        *,
        env: Mapping[str, str] | None = None,
        model: CodexRunner | None = None,
        nlp_loader: Callable[[str], tuple[Any, str]] = load_spacy,
        facts_backoff_s: tuple[float, ...] | None = None,
        wait: Callable[[float], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        env = os.environ if env is None else env
        self.settings = settings
        self.db = db
        self.sources = sources
        self.poller_settings = load_poller_settings(env)
        self.facts_settings = load_facts_settings(env)
        self.status_map = StatusMap.load(settings.private_dir)
        self.model = model or CodexRunner(settings)
        nlp, note = (
            nlp_loader(settings.spacy_model) if settings.mask_require_ner else (None, "name model off")
        )
        self.maskers = MaskerCache(settings, self.connect, nlp, note)
        self.runner = JobRunner(
            self.connect,
            sources.transcripts,
            self.deps,
            load_runner_settings(
                settings, lease_s=db.job_lease_s, qualify_ms=self.poller_settings.qualify_ms, env=env
            ),
            model=self.model,
        )
        self.facts_backoff_s = facts_backoff_s or _backoff(env, "HUB_FACTS_RETRY_S", "30,120,480")
        self._wait = wait
        self._facts_reported = False
        self.last_health: Any = None
        self.monitor: MonitorReading | None = None  # read by /healthz, set by the monitor loop
        self.monitor_limits = MonitorLimits(settings.health_facts_max_age_s, settings.health_queue_max_wait_s)
        self._clock = clock  # the monitor reading's time, on the same clock as /healthz
        # set by the process: is the single-instance lock still held, and how to stop when not
        self.lock_alive: Callable[[], bool] | None = None
        self.on_lock_lost: Callable[[], None] | None = None

    # ------------------------------------------------------------ plumbing
    def connect(self) -> psycopg.Connection:
        return connect_from(self.db)

    def deps(self) -> Deps:
        return Deps.from_settings(self.settings, masker=self.maskers.get(), runner=self.model)

    def close_interrupted_runs(self) -> int:
        """Runs left 'running' by a process that died are closed as failed. Call once at start,
        while holding the single-instance lock."""
        with self.connect() as conn, transaction(conn):
            return sum(bookkeeping.close_interrupted_runs(conn, lane) for lane in LANES)

    def facts_stale(self) -> bool:
        """True when a facts source is configured and the last good facts run is over 60 minutes
        old (or there is none)."""
        if self.sources.facts is None:
            return False
        with self.connect() as conn, transaction(conn):
            last, now = conn.execute(
                "select max(finished_at), now() from worker.sync_run where lane = 'facts' and status = 'ok'"
            ).fetchone()  # type: ignore[misc]
        return last is None or now - last > FACTS_STALE_AFTER

    def _sleep(self, ctx: LoopContext, seconds: float) -> None:
        if self._wait is not None:
            self._wait(seconds)
            return
        end = time.monotonic() + seconds
        while not ctx.stopping() and time.monotonic() < end:
            time.sleep(min(1.0, max(0.0, end - time.monotonic())))
            ctx.beat()

    # ------------------------------------------------------------ loop bodies
    def poll(self, ctx: LoopContext) -> None:
        with self.connect() as conn:
            poller.poll(conn, self.sources.transcripts, self.poller_settings)

    def run_jobs(self, ctx: LoopContext) -> None:
        self.runner.tick(ctx.stopping, ctx.beat)

    def sync_facts(self, ctx: LoopContext) -> None:
        source = self.sources.facts
        if source is None:
            if not self._facts_reported:
                log.warning("facts sync: not configured (no facts source); the loop stays idle")
                self._facts_reported = True
            return
        attempts = len(self.facts_backoff_s) + 1
        for attempt in range(attempts):
            try:
                with self.connect() as conn:
                    run_facts_sync(
                        conn,
                        source,
                        self.status_map,
                        self.facts_settings,
                        timeouts=Timeouts.from_settings(self.db, facts=True),
                    )
                    ctx.beat()
                    poller.recheck_open(conn, self.poller_settings)
                self.maskers.invalidate()
                return
            except Exception as exc:
                # design 4.7: database connection errors and BigQuery 5xx / network errors are
                # retried; a query error (4xx, a refused query) fails the run at once
                transient = is_transient(exc) or is_transient_source_error(exc)
                if not transient or attempt + 1 >= attempts or ctx.stopping():
                    raise
                delay = self.facts_backoff_s[attempt]
                log.warning("facts sync: transient failure, attempt %d of %d; again in %.0f s", attempt + 1,
                            attempts, delay)  # fmt: skip
                self._sleep(ctx, delay)

    def queue_idle(self) -> bool:
        with self.connect() as conn, transaction(conn):
            busy = conn.execute(
                "select exists (select 1 from worker.analysis_job j"
                " where j.state = 'running'"
                " or (j.state in ('queued', 'delayed') and j.next_attempt_at <= now()))"
            ).fetchone()
        return not (busy and busy[0])

    def check_model(self, ctx: LoopContext) -> None:
        result = self.model.health_check(queue_idle=self.queue_idle())
        self.last_health = result
        with self.connect() as conn, transaction(conn):
            now = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
            bookkeeping.put_state(
                conn,
                "analysis",
                "codex_health",
                watermark=now if result.status == "ok" else None,  # the watermark is the last good check
                detail={
                    "status": result.status,
                    "source": result.source,
                    "probed": result.probed,
                    "detail": result.detail,
                    "version": result.version,
                    "checked_at": now.isoformat(),
                },
            )
        if result.status != "ok":
            log.warning("model health: %s (%s)", result.status, result.source)

    def read_monitor(self, ctx: LoopContext | None = None) -> MonitorReading:
        """Read the conditions /healthz reports (design 4.7 alerts) and keep them for it. Ages
        count from today's working-hours start at the earliest, so the night does not count as
        a stale facts lane or a long wait. Counts and times only."""
        with self.connect() as conn, transaction(conn):
            row = conn.execute(_MONITOR_SQL).fetchone()
            paused, until = queue.paused_until(conn)
        assert row is not None
        now, facts_ok, waiting, oldest, health_status, health_at = row
        window = WorkWindow(self.settings.work_start, self.settings.work_stop)
        in_window = window.is_open(now)
        local = now.astimezone(IST)
        start = datetime.combine(local.date(), self.settings.work_start, IST)

        def age(at: datetime | None, *, from_start: bool) -> float | None:
            if from_start and in_window:
                at = max(at, start) if at is not None else start
            return None if at is None else max(0.0, (now - at).total_seconds())

        reading = MonitorReading(
            read_at=self._clock(),
            in_window=in_window,
            facts_configured=self.sources.facts is not None,
            facts_age_s=age(facts_ok, from_start=True),
            waiting_jobs=int(waiting or 0),
            oldest_wait_s=age(oldest, from_start=True) if oldest is not None else None,
            model_paused=paused,
            model_paused_until=until.isoformat() if paused and until is not None else None,
            model_health_status=str(health_status) if health_status is not None else None,
            model_health_age_s=age(health_at, from_start=False),
        )
        self.monitor = reading
        return reading

    def reclaim(self, ctx: LoopContext) -> None:
        # design 7.12: the lock belongs to a session; if that session died another process may
        # hold the lock now, and this one must stop
        if self.lock_alive is not None and not self.lock_alive():
            log.error("the single-instance lock was lost; stopping")
            if self.on_lock_lost is not None:
                self.on_lock_lost()
            return
        with self.connect() as conn:
            queue.reclaim_expired(conn, max_attempts=self.settings.analysis_max_attempts)

    def loops(self) -> list[Loop]:
        return default_loops(
            self.settings,
            {
                "poller": self.poll,
                "job_runner": self.run_jobs,
                "facts_sync": self.sync_facts,
                "codex_health": self.check_model,
                "lease_reclaimer": self.reclaim,
                "monitor": self.read_monitor,
            },
            facts_stale=self.facts_stale,
        )

    # ------------------------------------------------------------ housekeeping
    def sweep(self) -> None:
        with self.connect() as conn:
            poller.poll(conn, self.sources.transcripts, self.poller_settings, sweep=True)

    def recheck(self) -> None:
        with self.connect() as conn:
            poller.recheck_open(conn, self.poller_settings)

    def prune(self) -> dict[str, int]:
        with self.connect() as conn, transaction(conn):
            counts = conn.execute("select worker.prune_retention()").fetchone()[0]  # type: ignore[index]
        log.info(
            "retention prune: %d rate counters, %d access log rows, %d old cards",
            counts.get("rate_counter", 0),
            counts.get("access_log", 0),
            counts.get("lead_insight_history", 0),
        )
        return dict(counts)

    def housekeeping(self) -> list[tuple[str, Callable[[], None]]]:
        return default_housekeeping(
            {
                "late_transcript_sweep": self.sweep,
                "reconciliation": self.recheck,
                "prune_history": self._prune_step,
            }
        )

    def _prune_step(self) -> None:
        self.prune()

    def record_housekeeping(
        self, steps: list[tuple[str, Callable[[], None]]]
    ) -> list[tuple[str, Callable[[], None]]]:
        """Wrap the steps so the night's run is written to sync_run (lane housekeeping)."""
        failed: list[str] = []
        state: dict[str, int] = {}

        def start() -> None:
            with self.connect() as conn, transaction(conn):
                state["run_id"] = bookkeeping.start_run(conn, "housekeeping")

        def finish() -> None:
            if "run_id" not in state:
                return  # the run could not even be opened; the log says why
            with self.connect() as conn, transaction(conn):
                bookkeeping.finish_run(
                    conn, state["run_id"], ok=not failed, rows={"failed_steps": failed},
                    error=None if not failed else "failed steps: " + ",".join(failed),
                )  # fmt: skip

        def wrap(name: str, fn: Callable[[], None]) -> Callable[[], None]:
            def run() -> None:
                try:
                    fn()
                except Exception:
                    failed.append(name)
                    raise

            return run

        return [("open_run", start), *((n, wrap(n, f)) for n, f in steps), ("close_run", finish)]
