"""The worker's loop bodies and nightly steps, wired to the database, the sources and the model
(design 7.12). `__main__` builds one `Service` and hands its loops to the scheduler.

Loops (the table of design 7.12):
- poller, every 5 minutes: detect transcripts and create jobs (sync.poller.poll); then, with
  HUB_CALLS_REFRESH_MIN set, the calls refresh (sync.calls_refresh): a calls-only read when a
  fresh transcript waits for its call row, never beside a facts run (one lock for both);
- job_runner, continuous: two slots work the queue (job_runner.JobRunner);
- facts_sync, at the HUB_FACTS_AT times (default: on the hour in working hours), and at once on
  start when one of those times passed since the last good facts run (or there is none);
  transient failures are retried after 30 s, 2 min and 8 min (design 4.7);
  after each good run the leads that came back after being removed with their analysis get it back
  (hub_worker.archive.restore; never a model run), then the poller re-checks its open rows and the
  masking roster is reloaded.
  With no facts source configured the loop says so once and stays healthy;
- codex_health, every 15 minutes: the model runner's health check (a real job that succeeded in
  the last 15 minutes counts; otherwise one tiny probe, only when the queue is idle; `held`, with
  no probe, while the weekly limit floor holds); the result goes to sync_state (lane analysis,
  source codex_health) for the Ops page and alerts;
- lease_reclaimer, every minute, also outside working hours;
- monitor, every minute, also outside working hours: reads the conditions /healthz reports as
  warnings (facts age, the oldest waiting job, the model's pause and health record, today's quote
  pass rate, a burst of lead opens, the last access check, the database size the last facts run
  measured; see health and db_size). Its first tick (at start-up) and any later tick that finds
  the stored copy different also record the facts schedule in sync_state (lane facts, source
  schedule: the facts_stale limit /healthz uses and the facts times), which api.data_freshness
  reads for the app's data-age line (`facts_schedule`). With chat on it also reads today's chat
  runs and failures (`chat_failing`) and why chat is closed (`chat_closed`);
- lead_load, every HUB_LEAD_LOAD_EVERY_S seconds in working hours (sync.lead_load): loads a lead a
  person asked to see again, under the facts lock (when a fixed run or a calls refresh holds it, the
  tick only publishes its status row), on the day account's `lookup` allowance
  (`Sources.lead_lookup`). With HUB_LEAD_LOAD off it only publishes {"on": false} once;
- chat, every HUB_CHAT_EVERY_S seconds in working hours (chat.runner): answers lead-chat
  questions with its own slot and model runner, under the same weekly limit floor. With HUB_CHAT
  off (the default) it only publishes {"on": false} to sync_state once; the reclaimer then does
  nothing for chat. With HUB_CHAT_TX=on too, answers read the lead's stored call transcripts
  (chat.passages), a first question may fill missing calls from BigQuery on chat's own allowance
  (chat.tx_fill, `Sources.chat_transcripts`), and the job runner hands the masked text of every
  analysed batch to the store (chat.handoff); the database flag `chat_transcripts` switches each.

Housekeeping (`--housekeeping`), in order, each step on its own (a failure is logged and the next
step runs): the late transcript sweep (60 days; it records only the rows that can matter,
sync.poller), a re-check of open seen rows, `approach_stat`
and `persona_stat` (stats), the access check (access_check), the weekly quality audit
(quality.audit; off unless HUB_QUALITY_AUDIT is on: it re-reads a few analysed calls at high
effort and stores codes and counts only), the retention prune (worker.prune_retention, access-log
rows kept HUB_ACCESS_LOG_KEEP_DAYS; then worker.prune_seen, the seen-transcript rows that can never
matter again, final rows kept HUB_SWEEP_DAYS + 15 days, at least 30; then worker.prune_dials, the
packed dials kept HUB_FACTS_DIALS_KEEP_DAYS, only while the dials are on), the
export of the app-owned tables (app_export; off unless `sources.json` names the destinations, and
never run yet), and last the removal of quiet leads that were never analysed and of the India ids
with no lead (retention.step; off unless HUB_RETENTION_MODE is dry_run or on). The night's
`sync_run` row carries each step's counts. Whatever the chat switches say,
the chat steps of the prune end with the transcript store's retention (worker.prune_chat_tx), and
then the call list's "Called" ticks are pruned (worker.prune_call_list), guarded the same way, and
the lead loads' requests (worker.lead_load_reclaim, then worker.prune_lead_load: finished requests
kept HUB_LEAD_LOAD_KEEP_DAYS, which ends a loaded lead's grace before the removal step runs).

The weekly limit floor (model_limit, HUB_MODEL_WEEKLY_MIN_LEFT_PCT): one `LimitGuard` per process,
shared by every model call: the job runner's model runner, its health probe and the quality
audit's runner; its state is saved in sync_state (lane analysis, source model_limit). /healthz
reads it (`model_limit_snapshot`).

Each body opens its own connection for the tick and closes it, so nothing depends on session state
on the pooled connection.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg import errors as pg_errors

from hub_worker.access_check import run_access_check
from hub_worker.analysis.pipeline import Deps
from hub_worker.app_export import AppTableExport
from hub_worker.archive.mirror import run_archive_mirror
from hub_worker.archive.restore import restore_pending
from hub_worker.archive.writer import ArchiveTables
from hub_worker.captions.reader import CaptionReader, DbPeople, staff_file
from hub_worker.captions.settings import load_caption_settings
from hub_worker.chat.handoff import TxHandoff
from hub_worker.chat.prompt import ChatPrompt
from hub_worker.chat.runner import ChatRunner
from hub_worker.chat.settings import ChatSettings
from hub_worker.chat.status import OFF as CHAT_OFF
from hub_worker.chat.status import PROMPT_INVALID as CHAT_PROMPT_INVALID
from hub_worker.chat.status import ChatStatus
from hub_worker.chat.store import DbChatStore
from hub_worker.chat.transcripts import MASK_VERSION
from hub_worker.chat.tx_fill import TxFiller
from hub_worker.chat.tx_store import DbTxStore
from hub_worker.config import Settings, _backoff, facts_times
from hub_worker.db import bookkeeping, queue
from hub_worker.db.connection import Timeouts, connect_from, is_transient, transaction
from hub_worker.db.settings import DbSettings
from hub_worker.extraction.taxonomy import SummaryTerms
from hub_worker.health import MonitorLimits, MonitorReading
from hub_worker.job_runner import JobRunner, load_runner_settings
from hub_worker.logs import get_logger
from hub_worker.masking import Masker, MaskWords, load_spacy
from hub_worker.model_limit import (
    GuardSnapshot,
    LimitGuard,
    LimitReading,
    LimitUnreadable,
    SyncStateGuardStore,
)
from hub_worker.model_runner import CodexRunner
from hub_worker.quality.audit import run_weekly_audit
from hub_worker.quality.settings import load_audit_settings
from hub_worker.retention.settings import load_archive_settings, load_restore_settings
from hub_worker.retention.step import run_retention
from hub_worker.scheduler import (
    Loop,
    LoopContext,
    WorkWindow,
    default_housekeeping,
    default_loops,
    slot_passed_since,
)
from hub_worker.sources.bq_day import DayAccount
from hub_worker.sources.bq_runner import (
    DayAccountUnavailable,
    TotalBytesCapExceeded,
    is_transient_source_error,
)
from hub_worker.sources.facts import FactsSource, dials_on
from hub_worker.sources.transcripts import TranscriptSource
from hub_worker.stats import write_approach_stats, write_persona_stats
from hub_worker.status_map import StatusMap
from hub_worker.sync import poller
from hub_worker.sync.beat import STAGE_MAX_S
from hub_worker.sync.calls_refresh import CallsRefresher, check_settings, why_not_started
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.lead_load import EXPIRE_HOURS as LEAD_LOAD_EXPIRE_HOURS
from hub_worker.sync.lead_load import LeadLoader
from hub_worker.sync.settings import (
    lead_load_sweep_problem,
    load_calls_refresh_settings,
    load_facts_settings,
    load_lead_load_settings,
    load_poller_settings,
)
from hub_worker.workdays import IST

log = get_logger(__name__)

LANES = ("facts", "analysis", "housekeeping")

# The sync_state row api.data_freshness reads (20261209001600_freshness_follows_schedule): the
# facts lane's limit and times. The database takes the limit only from 1800 to 43200 seconds.
SCHEDULE_LANE = "facts"
SCHEDULE_SOURCE = "schedule"
# the archive mirror runs once a night: two nights and a little without one is overdue
MIRROR_OVERDUE_S = 50 * 3600
# the caption counts the sweep keeps for /healthz (sync_state lane analysis)
CAPTIONS_SOURCE = "captions"

# caption jobs finished in the last 7 days, and those ended by a caption refusal (counts only)
_CAPTIONS_REFUSED_SQL = """
select count(*) filter (where j.last_error like %s), count(*)
  from worker.analysis_job j
 where j.transcript_id like %s
   and j.state in ('done', 'skipped', 'failed')
   and j.finished_at >= now() - interval '7 days'
"""


# What the monitor loop reads, through the worker's views: counts and times only.
_MONITOR_SQL = """
select now(),
       (select max(r.finished_at) from worker.sync_run r where r.lane = 'facts' and r.status = 'ok'),
       (select count(*) from worker.analysis_job j where j.state in ('queued', 'delayed')),
       (select min(j.created_at) from worker.analysis_job j where j.state in ('queued', 'delayed')),
       (select s.detail ->> 'status' from worker.sync_state s
         where s.lane = 'analysis' and s.source = 'codex_health'),
       (select s.updated_at from worker.sync_state s where s.lane = 'analysis' and s.source = 'codex_health'),
       (select s.detail ->> 'status' from worker.sync_state s
         where s.lane = 'housekeeping' and s.source = 'access_check'),
       (select case when jsonb_typeof(s.detail -> 'differences') = 'number'
                    then (s.detail ->> 'differences')::integer end
          from worker.sync_state s where s.lane = 'housekeeping' and s.source = 'access_check'),
       (select coalesce(s.detail @> '{"enabled": true, "persona_low": true}'::jsonb, false)
          from worker.sync_state s where s.lane = 'housekeeping' and s.source = 'quality_audit'),
       (select coalesce(s.detail @> '{"enabled": true, "recall_low": true}'::jsonb, false)
          from worker.sync_state s where s.lane = 'housekeeping' and s.source = 'quality_audit'),
       (select case when jsonb_typeof(s.detail -> 'size_bytes') = 'number'
                    then (s.detail ->> 'size_bytes')::bigint end
          from worker.sync_state s where s.lane = 'facts' and s.source = 'db_size'),
       (select s.updated_at from worker.sync_state s where s.lane = 'facts' and s.source = 'db_size')
"""

# design 7.8: today's (IST) calls whose quotes were checked, and the quotes checked and passed,
# from the counts the validator already writes to call_analysis.checks
_QUOTES_TODAY_SQL = """
select count(*) filter (where q.checked > 0), coalesce(sum(q.checked), 0), coalesce(sum(q.passed), 0)
  from (
    select case when jsonb_typeof(ca.checks -> 'quotes_checked') = 'number'
                then (ca.checks ->> 'quotes_checked')::numeric else 0 end as checked,
           case when jsonb_typeof(ca.checks -> 'quotes_passed') = 'number'
                then (ca.checks ->> 'quotes_passed')::numeric else 0 end as passed
      from worker.call_analysis ca
     where ca.created_at >= (date_trunc('day', pg_catalog.now() at time zone 'Asia/Kolkata')
                             at time zone 'Asia/Kolkata')
  ) as q
"""


# Today's (IST) chat runs and failures, from the ledger the chat functions keep (counts only).
_CHAT_TODAY_SQL = """
select coalesce(sum(u.ran), 0), coalesce(sum(u.failed), 0)
  from worker.chat_usage u
 where u.day = (pg_catalog.now() at time zone 'Asia/Kolkata')::date
"""


@dataclass(frozen=True)
class Sources:
    transcripts: TranscriptSource
    facts: FactsSource | None = None  # None: no facts source configured (the loop stays idle)
    # the nightly export's destination (not a source; configured in the same private file).
    # None: not configured, the export step says so and does nothing
    exports: AppTableExport | None = None
    # the BigQuery day account both real sources count against (sources.bq_day); None with
    # sources that read no BigQuery (tests, the in-memory sources)
    bq_day: DayAccount | None = None
    # the lead chat's transcript fills: a transcript source on the day account's `chat`
    # allowance (built only with HUB_CHAT and HUB_CHAT_TX on); None: no fill from BigQuery
    chat_transcripts: Any | None = None
    # the warehouse archive's tables and writer (hub_worker.archive), built only with the archive key
    # and the `archive` object of the private sources file; None: the mirror is not configured
    archive: ArchiveTables | None = None
    # the archive's read-back queries (hub_worker.archive.reader: the proof before an analysed lead
    # is removed, the fetch of a restore), on the read key and the day account's `archive`
    # allowance; built whenever the `archive` object exists. None: nothing is proven or restored
    archive_reader: Any | None = None
    # the lead loads' lookups (sync.lead_load): a facts source on the day account's `lookup`
    # allowance, built only with HUB_LEAD_LOAD on and `sources.json`; None: no lead is loaded
    lead_lookup: Any | None = None
    # the lead loads' archive reader: the archive read-back with a bounded wait per call (the restore
    # of a loaded lead runs under the facts lock); None: a loaded lead's restore waits for the pass
    # after the next facts run
    lead_archive_reader: Any | None = None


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
        audit_runner: Callable[[Settings], Any] | None = None,
        chat_model: Any | None = None,
    ) -> None:
        env = os.environ if env is None else env
        self.settings = settings
        self.db = db
        self.sources = sources
        self.poller_settings = load_poller_settings(env)
        self.facts_settings = load_facts_settings(env)
        self.archive_settings = load_archive_settings(env)
        self.restore_settings = load_restore_settings(env)
        # whether HUB_BQ_ARCHIVE_CREDENTIALS names a key (the monitor warns archive_key_missing when
        # the archive mode is on without one)
        self.archive_key_set = bool((env.get("HUB_BQ_ARCHIVE_CREDENTIALS") or "").strip())
        # the calls refresh (sync.calls_refresh), off unless HUB_CALLS_REFRESH_MIN is set; one lock
        # keeps it and the fixed facts runs from overlapping
        self.refresh_settings = load_calls_refresh_settings(env)
        check_settings(self.refresh_settings, self.facts_settings)
        # without a day account, or with a reserve the facts allowance cannot hold, the refresh
        # stays off for this process and the rest of the worker starts
        refresh_off = why_not_started(
            self.refresh_settings,
            facts_times=facts_times(settings),
            facts_allowance=None if sources.bq_day is None else sources.bq_day.limit("facts"),
        )
        if refresh_off is not None:
            log.error("calls refresh: off for this process. %s", refresh_off)
        self._facts_lock = threading.Lock()
        self.facts_lock_beat_s = 20.0  # a facts run waiting for the lock beats this often
        self.facts_lock_beat_max_s = STAGE_MAX_S  # and for at most this long
        self.calls_refresher: CallsRefresher | None = None
        if self.refresh_settings.on and refresh_off is None:
            self.calls_refresher = CallsRefresher(
                lambda: self.connect(),
                self.refresh_settings,
                self.facts_settings,
                self.poller_settings,
                facts_times=facts_times(settings),
                work_stop=settings.work_stop,
                write_timeouts=Timeouts.from_settings(db, facts=True),
            )
        self.status_map = StatusMap.load(settings.private_dir)
        # the lead loads (sync.lead_load), off unless HUB_LEAD_LOAD=on and the lookup source exists
        self.lead_load_settings = load_lead_load_settings(env)
        self.lead_load_sweep = lead_load_sweep_problem(self.facts_settings.retention, self.poller_settings)
        self.lead_loader: LeadLoader | None = None
        if self.lead_load_settings.on and sources.lead_lookup is None:
            log.error("lead load: HUB_LEAD_LOAD is on but no lookup source is configured; it stays off")
        elif self.lead_load_settings.on:
            if self.lead_load_sweep is not None:
                log.warning("lead load: %s", self.lead_load_sweep)
            self.lead_loader = LeadLoader(
                lambda: self.connect(),
                sources.lead_lookup,
                self.lead_load_settings,
                self.facts_settings,
                self.status_map,
                worker_id=queue.make_worker_id(),
                work_start=settings.work_start,
                work_stop=settings.work_stop,
                account=sources.bq_day,
                archive_reader=sources.lead_archive_reader,
                write_timeouts=Timeouts.from_settings(db, facts=True),
            )
        self._lead_load_off_published = False
        self.model = model or CodexRunner(settings)
        # the weekly limit floor: one guard for every model call of this process, its state saved
        self.limit_guard: LimitGuard | None = None
        if settings.model_floor_pct > 0:
            reader = getattr(self.model, "read_limits", None)
            self.limit_guard = LimitGuard(
                settings.model_floor_pct,
                reader=reader if callable(reader) else _no_reader,
                check_s=settings.model_limit_check_s,
                check_runs=settings.model_limit_check_runs,
                store=SyncStateGuardStore(self.connect),
                clock=clock,
            )
            _use_guard(self.model, self.limit_guard)
        nlp, note = (
            nlp_loader(settings.spacy_model) if settings.mask_require_ner else (None, "name model off")
        )
        self.maskers = MaskerCache(settings, self.connect, nlp, note)
        # the caption transcripts (hub_worker.captions, HUB_CAPTIONS_MODE): every consumer of
        # transcript text (the job runner, the chat's fills, the quality audit) reads through the
        # caption reader; the detect poll and the sweep read the source itself (no text)
        self.caption_settings = load_caption_settings(env)
        self._mask_keep: frozenset[str] | None = None
        self.people = DbPeople(self.connect, self._keep_words, staff_file(settings.private_dir))
        self.captions = self.caption_reader(sources.transcripts)
        # the lead chat's call transcripts (HUB_CHAT and HUB_CHAT_TX on): the store's functions and
        # the analysis hand-off; off, the job runner runs exactly as before (no hand-off)
        chat_settings = settings.chat or ChatSettings()
        tx_on = chat_settings.on and chat_settings.tx_on
        self.tx_store: DbTxStore | None = DbTxStore() if tx_on else None
        handoff = None
        if self.tx_store is not None:
            handoff = TxHandoff(
                self.tx_store,
                require_ner=settings.mask_require_ner,
                passage_chars=chat_settings.tx_passage_chars,
            )
        self.runner = JobRunner(
            self.connect,
            self.captions,
            self.deps,
            load_runner_settings(
                settings, lease_s=db.job_lease_s, qualify_ms=self.poller_settings.qualify_ms, env=env
            ),
            model=self.model,
            guard=self.limit_guard,
            handoff=handoff,
        )
        # the lead chat (chat.runner): built only with HUB_CHAT=on; off, its loop publishes
        # {"on": false} once and nothing else runs
        self.chat_settings = settings.chat or ChatSettings()
        self.chat_store = DbChatStore()
        window = WorkWindow(settings.work_start, settings.work_stop)
        self.chat_status = ChatStatus(self.chat_settings, window, self.chat_store, clock=clock)
        self.chat_runner: ChatRunner | None = None
        self._chat_off_published = False
        self._clock = clock
        if self.chat_settings.usable:
            self.chat_runner = self._build_chat(env, chat_model)
        elif self.chat_settings.on:
            # HUB_CHAT=on without a usable prompt: run everything else, chat stays disabled
            log.error("chat: HUB_CHAT is on but its prompt cannot be used; chat stays off (%s)",
                      self.chat_settings.prompt_problem)  # fmt: skip
        self.facts_backoff_s = facts_backoff_s or _backoff(env, "HUB_FACTS_RETRY_S", "30,120,480")
        # the weekly quality audit (design 7.8): its own model runner at its own effort
        self.audit_settings = load_audit_settings(env)
        self._audit_runner = audit_runner or (lambda s: CodexRunner(s, guard=self.limit_guard))
        self._pause_base_s = self.runner.settings.pause_base_s
        self._wait = wait
        self._facts_reported = False
        self.last_health: Any = None
        # the detect poll skips until this time: the day's transcript allowance is used up
        self._poll_paused_until: datetime | None = None
        self.monitor: MonitorReading | None = None  # read by /healthz, set by the monitor loop
        self.monitor_limits = MonitorLimits(
            settings.health_facts_max_age_s,
            settings.health_queue_max_wait_s,
            quote_pass_min=settings.health_quote_pass_min,
            quote_min_calls=settings.health_quote_min_calls,
            db_size=self.facts_settings.size_watch,
            captions_unread_warn=self.caption_settings.unread_warn,
        )
        self._clock = clock  # the monitor reading's time, on the same clock as /healthz
        # set by the process: is the single-instance lock still held, and how to stop when not
        self.lock_alive: Callable[[], bool] | None = None
        self.on_lock_lost: Callable[[], None] | None = None

    # ------------------------------------------------------------ plumbing
    def connect(self) -> psycopg.Connection:
        return connect_from(self.db)

    def caption_reader(self, source: Any) -> CaptionReader:
        """`source` as the consumers of transcript text read it (hub_worker.captions)."""
        return CaptionReader(source, self.caption_settings, self.people, self._keep_words)

    def _keep_words(self) -> frozenset[str]:
        """The private keep words (never a name), read once: the caption reader's roles and scrub."""
        if self._mask_keep is None:
            self._mask_keep = MaskWords.load(self.settings.private_dir).keep
        return self._mask_keep

    def _build_chat(self, env: Mapping[str, str], chat_model: Any | None) -> ChatRunner:
        """The chat runner: its own model runner (the chat's timeout and attempts; same model,
        effort, gate, isolation and weekly limit floor as every other model call)."""
        c = self.chat_settings
        model = chat_model or CodexRunner(
            replace(self.settings, codex_timeout_s=c.timeout_s, codex_max_attempts=c.max_attempts),
            guard=self.limit_guard,
        )
        _use_guard(model, self.limit_guard)
        prompt_v2 = filler = None
        if c.tx_on and c.tx_problem is not None:
            log.error("chat transcripts: prompt v2 cannot be used; chat answers with v1 and no "
                      "transcripts (%s)", c.tx_problem)  # fmt: skip
        elif c.tx_usable:
            prompt_v2 = ChatPrompt.load_v2(self.settings.private_dir)
            if self.sources.chat_transcripts is not None:
                filler = TxFiller(
                    self.caption_reader(self.sources.chat_transcripts),
                    self.maskers.get,
                    require_ner=self.settings.mask_require_ner,
                    query_max_bytes=c.tx_query_max_bytes,
                    fill_max_chars=c.tx_fill_max_chars,
                    passage_chars=c.tx_passage_chars,
                    fill_timeout_s=c.tx_fill_timeout_s,
                    texts=self.runner.texts,
                )
        return ChatRunner(
            self.connect,
            self.chat_store,
            model,
            self.maskers.get,
            ChatPrompt.load(self.settings.private_dir),
            c,
            self.chat_status,
            model_name=self.settings.model,
            require_ner=self.settings.mask_require_ner,
            program_names=SummaryTerms.load(self.settings.private_dir).program_names,
            guard=self.limit_guard,
            pause_s=self.runner.settings.pause_base_s,
            clock=self._clock,
            tx_store=self.tx_store,
            prompt_v2=prompt_v2,
            filler=filler,
        )

    def abort(self) -> None:
        """The drain time is over: end every model process (analysis and chat); their work comes
        back through lease expiry."""
        self.runner.abort()
        if self.chat_runner is not None:
            self.chat_runner.abort()

    def deps(self) -> Deps:
        return Deps.from_settings(self.settings, masker=self.maskers.get(), runner=self.model)

    def model_held(self) -> bool:
        """True while the weekly limit floor holds every model call (no reading is taken)."""
        return self.limit_guard is not None and self.limit_guard.holding() is not None

    def model_limit_snapshot(self) -> GuardSnapshot | None:
        """The weekly limit floor as it stands, for /healthz; None when the floor is off."""
        if self.limit_guard is None:
            return None
        window = WorkWindow(self.settings.work_start, self.settings.work_stop)
        return self.limit_guard.snapshot(in_window=window.is_open(datetime.fromtimestamp(self._clock(), UTC)))

    def close_interrupted_runs(self) -> int:
        """Runs left 'running' by a process that died are closed as failed. Call once at start,
        while holding the single-instance lock."""
        with self.connect() as conn, transaction(conn):
            return sum(bookkeeping.close_interrupted_runs(conn, lane) for lane in LANES)

    def facts_stale(self) -> bool:
        """True when a facts source is configured and one of the facts times passed since the last
        good facts run finished, or there is none (`scheduler.slot_passed_since`): the start-up
        rule that runs the facts sync at once."""
        if self.sources.facts is None:
            return False
        with self.connect() as conn, transaction(conn):
            last, now = conn.execute(
                "select max(finished_at), now() from worker.sync_run where lane = 'facts' and status = 'ok'"
            ).fetchone()  # type: ignore[misc]
        return slot_passed_since(facts_times(self.settings), last, now)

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
        """One detect poll. When the day's transcript allowance is used up the poll skips until it
        resets (00:00 IST), saying so once, and never counts as a failed tick; while the day
        account cannot be read or saved, each poll skips (no BigQuery read runs then). Then, with
        the calls refresh on, its turn (`_refresh_calls`, on the facts allowance), also while the
        poll skips; an unexpected error of the poll itself skips it and propagates as before."""
        now = datetime.fromtimestamp(self._clock(), UTC)
        paused = False
        if self._poll_paused_until is not None:
            if now < self._poll_paused_until:
                paused = True
            else:
                self._poll_paused_until = None
                log.info("transcript poll: the day's transcript allowance has reset; polling again")
        if not paused:
            try:
                with self.connect() as conn:
                    poller.poll(
                        conn, self.sources.transcripts, self.poller_settings, captions=self.caption_settings
                    )
            except TotalBytesCapExceeded as exc:
                if exc.resets_at is None:
                    raise
                self._poll_paused_until = exc.resets_at
                log.warning(
                    "transcript poll: the day's BigQuery transcript allowance is used up; polls skip "
                    "until %s",
                    exc.resets_at.isoformat(),
                )
            except DayAccountUnavailable:
                log.warning("transcript poll: skipped, the BigQuery day account cannot be read or saved")
        self._refresh_calls(ctx)

    def _refresh_calls(self, ctx: LoopContext | None) -> None:
        """The calls refresh's turn in the poll tick (sync.calls_refresh): only while no fixed
        facts run holds the facts lock (else a `fixed_run_running` skip). Never raises."""
        refresher, source = self.calls_refresher, self.sources.facts
        if refresher is None or source is None or not callable(getattr(source, "calls_between", None)):
            return
        if ctx is not None and ctx.stopping():
            return
        if not self._facts_lock.acquire(blocking=False):
            refresher.skipped("fixed_run_running")
            return
        try:
            account = self.sources.bq_day
            room = None if account is None else (lambda keep: account.room("facts", keep=keep))
            refresher.tick(source, room=room, beat=None if ctx is None else ctx.beat)
        except Exception:
            log.error("calls refresh: failed unexpectedly; the poll goes on", exc_info=True)
        finally:
            self._facts_lock.release()

    def run_lead_load(self, ctx: LoopContext) -> None:
        """The lead loads' turn (sync.lead_load): only while no fixed facts run or calls refresh holds
        the facts lock; otherwise the status row alone. Off (or on without a lookup source): once,
        the status row says off."""
        loader = self.lead_loader
        if loader is None:
            if not self._lead_load_off_published:
                with self.connect() as conn, transaction(conn):
                    bookkeeping.put_state(conn, "facts", "lead_load", watermark=None, detail={"on": False})
                self._lead_load_off_published = True
            return
        if ctx.stopping():
            return
        if not self._facts_lock.acquire(blocking=False):
            loader.publish_only()
            return
        try:
            loader.tick(ctx.beat)
        finally:
            self._facts_lock.release()

    def _take_facts_lock(self, ctx: LoopContext) -> bool:
        """Wait for the facts lock (a calls refresh may hold it for one read). The wait beats the
        loop's heartbeat for at most `facts_lock_beat_max_s` (the longest stage), then stops beating
        so a refresh that hangs shows as a stale heartbeat; False when the worker stops first."""
        started = time.monotonic()
        quiet = False
        while not self._facts_lock.acquire(timeout=self.facts_lock_beat_s):
            if ctx.stopping():
                return False
            if time.monotonic() - started <= self.facts_lock_beat_max_s:
                ctx.beat()
            elif not quiet:
                quiet = True
                log.warning(
                    "facts sync: waited %.0f s for a calls refresh to finish; no longer beating",
                    self.facts_lock_beat_max_s,
                )
        return True

    def run_jobs(self, ctx: LoopContext) -> None:
        self.runner.tick(ctx.stopping, ctx.beat)

    def run_chat(self, ctx: LoopContext) -> None:
        """The chat loop. Off (or on without a usable prompt): once, publish the status row as
        off (so a row left by an earlier process with chat on reads as off, not as a worker that
        stopped answering; with the prompt problem it carries `reason: prompt_invalid`), then
        close chat requests an earlier process left open (worker.chat_reclaim, guarded: before
        the chat migration it does not exist)."""
        if self.chat_runner is not None:
            self.chat_runner.tick(ctx.stopping, ctx.beat)
            return
        if self._chat_off_published:
            return
        detail = dict(CHAT_OFF)
        if self.chat_settings.on:
            detail["reason"] = CHAT_PROMPT_INVALID
        with self.connect() as conn:
            self.chat_status.publish(conn, detail, force=True)
        self._chat_off_published = True
        counts, outcome = self._chat_step("chat reclaim at start", self.chat_store.reclaim)
        if outcome == "ok" and (counts.get("failed") or counts.get("expired")):
            log.info("chat reclaim at start: %d failed, %d expired", int(counts.get("failed") or 0),
                     int(counts.get("expired") or 0))  # fmt: skip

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
                # each attempt holds the facts lock (a calls refresh never runs beside it); it is
                # released before a backoff sleep
                if not self._take_facts_lock(ctx):
                    log.info("facts sync: stopping while waiting for a calls refresh; not run")
                    return
                try:
                    with self.connect() as conn:
                        # the run and the re-check beat the loop's heartbeat between
                        # their stages and batches, and while a stage waits (sync.beat)
                        run_facts_sync(
                            conn,
                            source,
                            self.status_map,
                            self.facts_settings,
                            timeouts=Timeouts.from_settings(self.db, facts=True),
                            beat=ctx.beat,
                        )
                        ctx.beat()
                        # the analysis of leads that came back, before their transcripts are
                        # decided again (hub_worker.archive.restore)
                        self.restore(conn)
                        ctx.beat()
                        self.recheck_after_facts(conn, ctx.beat)
                finally:
                    self._facts_lock.release()
                self.maskers.invalidate()
                self.people.invalidate()  # the caption reader's roster, like the masker's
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

    def recheck_after_facts(self, conn: psycopg.Connection, beat: Callable[[], None]) -> None:
        """The re-check of open transcripts after a committed facts run (sync.poller.recheck_open):
        never raises, so its failure cannot make the facts run, warehouse reads included, run
        again; the rows stay open and the next poll and the next run decide them again."""
        try:
            poller.recheck_open(conn, self.poller_settings, beat=beat)
        except Exception as exc:
            log.error("facts sync: the run is stored, but the open transcripts could not be re-checked"
                      " (%s); the next poll decides them", type(exc).__name__)  # fmt: skip

    def restore(self, conn: psycopg.Connection) -> dict[str, Any]:
        """The restore pass after a facts run (hub_worker.archive.restore): never raises, so a
        restore problem cannot fail the facts run that has already committed; its leads stay
        pending (their transcripts wait, at most HUB_RESTORE_WAIT_HOURS) and the next run tries
        again."""
        try:
            return restore_pending(conn, self.sources.archive_reader, self.restore_settings)
        except Exception as exc:
            log.error("restore: failed (%s); the leads stay pending and the next facts run tries again",
                      type(exc).__name__)  # fmt: skip
            return {"failed": type(exc).__name__}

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
        if result.status not in ("ok", "held"):  # the floor logs its own changes (model_limit)
            log.warning("model health: %s (%s)", result.status, result.source)

    def read_monitor(self, ctx: LoopContext | None = None) -> MonitorReading:
        """Read the conditions /healthz reports (design 4.7 alerts) and keep them for it. Ages
        count from today's working-hours start at the earliest, so the night does not count as
        a stale facts lane or a long wait. Counts and times only. Also records the facts schedule
        when the stored copy differs (`record_facts_schedule`), after the reading is kept."""
        with self.connect() as conn, transaction(conn):
            row = conn.execute(_MONITOR_SQL).fetchone()
            paused, until = queue.paused_until(conn)
            quotes = conn.execute(_QUOTES_TODAY_SQL).fetchone()
            burst = conn.execute(
                "select worker.lead_open_burst(%s)", [self.settings.health_lead_opens_max]
            ).fetchone()[0]  # type: ignore[index]
            stored = conn.execute(
                "select detail from worker.sync_state where lane = %s and source = %s",
                [SCHEDULE_LANE, SCHEDULE_SOURCE],
            ).fetchone()
        assert row is not None and quotes is not None
        now, facts_ok, waiting, oldest, health_status, health_at, access_status, access_diffs = row[:8]
        quality_persona_low, quality_recall_low, size_bytes, size_at = row[8:]
        quote_calls, checked, passed = quotes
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
            quote_calls_today=int(quote_calls or 0),
            quote_pass_rate_today=float(passed) / float(checked) if checked else None,
            lead_open_users_over=int(burst.get("users_over", 0)),
            lead_open_max=int(burst.get("max_opens", 0)),
            access_check_status=str(access_status) if access_status is not None else None,
            access_check_differences=int(access_diffs or 0),
            quality_persona_low=bool(quality_persona_low),
            quality_recall_low=bool(quality_recall_low),
            db_size_bytes=int(size_bytes) if size_bytes is not None else None,
            db_size_age_s=age(size_at, from_start=False),
            **self._chat_reading(in_window),
            **self._lead_load_reading(),
            **self._retention_reading(now),
            **self._captions_reading(),
        )
        self.monitor = reading
        if stored is None or stored[0] != self.facts_schedule():
            self.record_facts_schedule()
        if self.limit_guard is not None:
            self.limit_guard.flush()  # a stop whose save failed is saved again
        return reading

    def _chat_reading(self, in_window: bool) -> dict[str, Any]:
        """With chat on: today's (IST) chat runs and failures from worker.chat_usage, and why chat
        is closed while in working hours (None when open). Counts and codes only. Off: nothing;
        on without a usable prompt: only that (/healthz warns chat_prompt_invalid)."""
        if self.chat_runner is None:
            return {"chat_prompt_invalid": True} if self.chat_settings.on else {}
        tx_invalid = self.chat_settings.tx_on and self.chat_settings.tx_problem is not None
        ran = failed = 0
        try:
            with self.connect() as conn, transaction(conn):
                row = conn.execute(_CHAT_TODAY_SQL).fetchone()
            if row is not None:
                ran, failed = int(row[0] or 0), int(row[1] or 0)
        except psycopg.Error:
            log.warning("monitor: today's chat figures could not be read")
        reason = None
        current = self.chat_status.current
        if in_window and current is not None and not current.get("open"):
            reason = current.get("reason") or "closing"  # in the window, not open: past the last claim
        out: dict[str, Any] = {"chat_on": True, "chat_ran_today": ran, "chat_failed_today": failed,
                               "chat_reason": reason}  # fmt: skip
        if tx_invalid:  # HUB_CHAT_TX=on and prompt v2 cannot be used: chat runs on v1
            out["chat_prompt_invalid"] = True
        return out

    def _lead_load_reading(self) -> dict[str, Any]:
        """With the lead loads on: today's counts (worker.lead_load_counts; counts only, never an id or
        a person) and whether HUB_SWEEP_DAYS reaches a loaded lead's old calls. Off: nothing. A failed
        read is logged and reads as nothing but the switch."""
        if self.lead_loader is None:
            return {}
        out: dict[str, Any] = {
            "lead_load_on": True,
            "lead_load_sweep_overlap": self.lead_load_sweep is not None,
        }
        try:
            with self.connect() as conn, transaction(conn):
                counts = dict(conn.execute("select worker.lead_load_counts()").fetchone()[0] or {})  # type: ignore[index]
        except psycopg.Error:
            log.warning("monitor: the lead load figures could not be read")
            return out
        out["lead_load_loaded_today"] = int(counts.get("loaded", 0) or 0)
        out["lead_load_failed_today"] = int(counts.get("failed", 0) or 0)
        out["lead_load_probe_max"] = int(counts.get("probe_max", 0) or 0)
        out["lead_load_oldest_queued_s"] = int(counts.get("oldest_queued_s", 0) or 0)
        return out

    def _captions_reading(self) -> dict[str, Any]:
        """The caption transcripts for the monitor (hub_worker.captions): the rows the last sweep
        left unread (sync_state lane analysis, source captions; nothing before a sweep counted them)
        and, with the mode on, the caption jobs of the last 7 days and those a caption refusal
        ended. Counts only; a failed read is logged and reads as nothing."""
        out: dict[str, Any] = {}
        try:
            with self.connect() as conn, transaction(conn):
                row = conn.execute(
                    "select detail from worker.sync_state where lane = 'analysis' and source = %s",
                    [CAPTIONS_SOURCE],
                ).fetchone()
                refused = None
                if self.caption_settings.on:
                    refused = conn.execute(_CAPTIONS_REFUSED_SQL, ["captions\\_%", "vtt-%"]).fetchone()
        except psycopg.Error:
            log.warning("monitor: the caption figures could not be read")
            return out
        detail = row[0] if row is not None and isinstance(row[0], dict) else None
        if detail is not None and isinstance(detail.get("unread"), int):
            out["captions_unread"] = int(detail["unread"])
            out["captions_mode"] = self.caption_settings.mode
        if refused is not None:
            out["captions_refused_7d"] = int(refused[0] or 0)
            out["captions_finished_7d"] = int(refused[1] or 0)
        return out

    def _retention_reading(self, now: datetime) -> dict[str, Any]:
        """The restore's counts (worker.retired_counts) and the archive mirror's state for the
        monitor: counts and flags only. A failed read is logged and reads as nothing."""
        out: dict[str, Any] = {}
        mirror_on = self.archive_settings.on
        out["archive_key_missing"] = mirror_on and not self.archive_key_set
        try:
            with self.connect() as conn, transaction(conn):
                figures = dict(conn.execute("select worker.retired_counts(false)").fetchone()[0] or {})  # type: ignore[index]
                night_row = conn.execute(
                    "select detail -> 'analysed' ->> 'too_large' from worker.sync_state"
                    " where lane = 'housekeeping' and source = 'retention'"
                ).fetchone()
                night = None
                if mirror_on:
                    row = conn.execute(
                        "select detail -> 'night' ->> 'at' from worker.sync_state"
                        " where lane = 'housekeeping' and source = 'archive_mirror'"
                    ).fetchone()
                    night = row[0] if row else None
        except psycopg.Error:
            log.warning("monitor: the restore figures could not be read")
            return out
        out["restore_pending"] = int(figures.get("pending", 0) or 0)
        out["restore_pending_long"] = int(figures.get("pending_stuck", 0) or 0)
        out["restore_row_missing"] = int(figures.get("row_missing", 0) or 0)
        out["restore_failed"] = int(figures.get("failed", 0) or 0)
        out["restore_partial"] = int(figures.get("partial", 0) or 0)
        out["restore_too_large"] = int(figures.get("pending_too_large", 0) or 0)
        too_large = night_row[0] if night_row else None
        out["proof_too_large"] = int(too_large) if too_large and str(too_large).isdigit() else 0
        if mirror_on and night:
            try:
                last = datetime.fromisoformat(str(night))
                out["archive_mirror_overdue"] = (now - last).total_seconds() > MIRROR_OVERDUE_S
            except ValueError:
                out["archive_mirror_overdue"] = True
        return out

    def facts_schedule(self) -> dict[str, Any]:
        """The facts schedule as api.data_freshness reads it: `facts_max_age_s`, the facts_stale
        limit /healthz uses (Settings.health_facts_max_age_s, in whole seconds), and `times`, the
        facts times (IST, HH:MM). Nothing secret."""
        return {
            "facts_max_age_s": round(self.settings.health_facts_max_age_s),
            "times": [t.strftime("%H:%M") for t in facts_times(self.settings)],
        }

    def record_facts_schedule(self) -> bool:
        """Write `facts_schedule()` to sync_state (lane facts, source schedule; no watermark).
        Returns True when the stored row changed. The monitor calls it at start-up and whenever
        the stored copy differs (a new HUB_FACTS_AT or limit, a row removed by hand)."""
        schedule = self.facts_schedule()
        with self.connect() as conn, transaction(conn):
            changed = bookkeeping.put_state(
                conn, SCHEDULE_LANE, SCHEDULE_SOURCE, watermark=None, detail=schedule
            )
        if changed:
            log.info("facts schedule recorded: %s, facts_stale after %d s", ",".join(schedule["times"]),
                     schedule["facts_max_age_s"])  # fmt: skip
        return changed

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
        if self.lead_loader is not None:
            # lead loads whose lease passed go back to the queue (or fail after two tries); queued
            # ones expire after 14 hours. Guarded: a problem here never skips the chat's reclaim
            self._chat_step("lead load reclaim", self._reclaim_lead_loads,
                            absent="the lead load functions are not installed")  # fmt: skip
        if self.chat_runner is not None:
            # chat requests whose lease passed fail as worker_lost (never re-queued); queued ones
            # left by a worker that is down expire
            with self.connect() as conn:
                counts = self.chat_store.reclaim(conn)
            if counts.get("failed") or counts.get("expired"):
                log.info("chat reclaim: %d failed (lease passed), %d expired", int(counts.get("failed") or 0),
                         int(counts.get("expired") or 0))  # fmt: skip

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
                "lead_load": self.run_lead_load,
                "chat": self.run_chat,
            },
            facts_stale=self.facts_stale,
            lead_load_every_s=self.lead_load_settings.every_s,
        )

    # ------------------------------------------------------------ housekeeping
    # Each step returns a small dict of counts, written to the night's sync_run row.
    def sweep(self) -> dict[str, Any]:
        """The late-transcript sweep. When the day's transcript allowance is used up, or the day
        account cannot be read or saved, it skips and says so (not a failed step)."""
        try:
            with self.connect() as conn:
                r = poller.poll(
                    conn,
                    self.sources.transcripts,
                    self.poller_settings,
                    sweep=True,
                    captions=self.caption_settings,
                )
        except TotalBytesCapExceeded:
            log.warning("late transcript sweep: skipped, the day's BigQuery transcript allowance is used up")
            return {"skipped": "bq_day_spent"}
        except DayAccountUnavailable:
            log.warning("late transcript sweep: skipped, the BigQuery day account cannot be read or saved")
            return {"skipped": "bq_day_unsaved"}
        return {"detected": r.detected, "new_rows": r.new_rows, "jobs_created": r.jobs_created,
                "still_open": r.still_open, "waiting_for_call": r.waiting_for_call,
                "closed_call_not_loaded": r.closed_call_not_loaded,
                "skipped": {reason: r.skipped.get(reason, 0) for reason in poller.SKIP_REASONS},
                "captions": self._caption_counts(r)}  # fmt: skip

    def _caption_counts(self, r: poller.PollReport) -> dict[str, Any]:
        """The sweep's caption counts (hub_worker.captions), also kept in sync_state (lane analysis,
        source captions) for /healthz: `unread` is the completed rows without an id not recorded,
        all of them with the mode off or dry_run, the deferred ones with it on. Counts only; a
        failed write is logged and never fails the sweep."""
        mode = self.caption_settings.mode
        unread = r.captions_deferred if self.caption_settings.on else r.captions_no_id
        counts = {"mode": mode, "unread_no_id": r.captions_no_id, "detected": r.captions_detected,
                  "recorded": r.captions_recorded, "deferred": r.captions_deferred,
                  "already_seen": r.captions_already_seen}  # fmt: skip
        try:
            with self.connect() as conn, transaction(conn):
                at = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
                detail = {
                    "mode": mode, "unread": unread, "deferred": r.captions_deferred, "at": at.isoformat()
                }  # fmt: skip
                bookkeeping.put_state(conn, "analysis", CAPTIONS_SOURCE, watermark=None, detail=detail)
        except psycopg.Error as exc:
            log.warning(
                "late transcript sweep: the caption counts could not be kept (%s)", type(exc).__name__
            )
        return counts

    def recheck(self) -> dict[str, int]:
        with self.connect() as conn:
            r = poller.recheck_open(conn, self.poller_settings)
        return {"jobs_created": r.jobs_created, "still_open": r.still_open,
                "waiting_for_call": r.waiting_for_call,
                "closed_call_not_loaded": r.closed_call_not_loaded}  # fmt: skip

    def approach_stats(self) -> dict[str, Any]:
        with self.connect() as conn:
            r = write_approach_stats(conn)
        if r.skipped_no_codes:
            return {"skipped": "no approach codes yet"}
        return {"units": r.units, "cells": r.cells, "rows": r.rows, "gate_passed": r.passed}

    def persona_stats(self) -> dict[str, int]:
        with self.connect() as conn:
            r = write_persona_stats(conn, self.settings.item_method)
        return {"personas": r.personas, "written": r.written, "unchanged": r.unchanged,
                "kept_import_rows": r.kept_import_rows}  # fmt: skip

    def access_check(self) -> dict[str, int]:
        with self.connect() as conn:
            r = run_access_check(conn, Timeouts.from_settings(self.db, facts=True))
        if not r.ok:
            # recorded first, then the step fails so the night's run shows it
            raise AccessCheckFailed(f"access check: {len(r.differences)} of {r.users_checked} users differ")
        return {"users_checked": r.users_checked, "differences": 0}

    def quality_audit(self) -> dict[str, Any]:
        """The weekly quality audit (design 7.8); off unless HUB_QUALITY_AUDIT is on."""
        s = self.audit_settings
        audit_settings = replace(self.settings, effort=s.effort)

        def deps() -> Deps:
            runner = self._audit_runner(audit_settings)
            _use_guard(runner, self.limit_guard)  # the same floor as every other model call
            return Deps.from_settings(audit_settings, masker=self.maskers.get(), runner=runner)

        return run_weekly_audit(
            self.connect,
            self.captions,
            deps,
            s,
            window=WorkWindow(self.settings.work_start, self.settings.work_stop),
            queue_idle=self.queue_idle,
            effort=s.effort,
            pause_s=self._pause_base_s,
            qualify_ms=self.poller_settings.qualify_ms,
            model_held=self.model_held,
        )

    def prune(self) -> dict[str, Any]:
        """The retention prunes, then, last and each on its own, the chat's two steps (which never
        fail or skip the prunes before them)."""
        return {**self._prune_retention(), **self.prune_chat()}

    def _prune_retention(self) -> dict[str, Any]:
        days = self.settings.access_log_keep_days
        keep_seen = self.poller_settings.seen_keep_days
        with self.connect() as conn, transaction(conn):
            counts = conn.execute("select worker.prune_retention(%s)", [days]).fetchone()[0]  # type: ignore[index]
        log.info(
            "retention prune: %d rate counters, %d access log rows (kept %d days), %d old cards, "
            "%d quality audit rows",
            counts.get("rate_counter", 0),
            counts.get("access_log", 0),
            days,
            counts.get("lead_insight_history", 0),
            counts.get("quality_audit", 0),
        )
        # the seen-transcript record (worker.prune_seen), after the sweep and the re-check; its own
        # transaction, so the retention prune above stands even if this one fails
        with self.connect() as conn, transaction(conn):
            seen = conn.execute("select worker.prune_seen(%s)", [keep_seen]).fetchone()[0]  # type: ignore[index]
        log.info(
            "seen-transcript prune: %d useless closed rows, %d final rows older than %d days",
            seen.get("useless", 0),
            seen.get("old", 0),
            keep_seen,
        )
        out: dict[str, Any] = {
            **counts,
            "access_log_keep_days": days,
            "seen_useless": seen.get("useless", 0),
            "seen_old": seen.get("old", 0),
            "seen_keep_days": keep_seen,
        }
        # the packed dials without a call row (lead_dial), kept HUB_FACTS_DIALS_KEEP_DAYS; only
        # while the facts runs keep them (the same test the facts run makes): with the dials off
        # nothing is pruned, and after the documented rollback (off, then the down migration)
        # the function is gone. Its own transaction, so the prunes above stay done if it fails.
        if not dials_on(self.sources.facts):
            log.info("dials prune: skipped, the dials are off")
            return {**out, "dials_prune": "off"}
        keep = self.facts_settings.dials_keep_days
        with self.connect() as conn, transaction(conn):
            dials = conn.execute("select worker.prune_dials(%s)", [keep]).fetchone()[0]  # type: ignore[index]
        log.info(
            "dials prune: %d leads' dials deleted, %d trimmed (kept %d days)",
            dials.get("lead_dial_deleted", 0),
            dials.get("lead_dial_trimmed", 0),
            keep,
        )
        return {
            **out,
            "lead_dial_deleted": dials.get("lead_dial_deleted", 0),
            "lead_dial_trimmed": dials.get("lead_dial_trimmed", 0),
            "dials_keep_days": keep,
        }

    def prune_chat(self) -> dict[str, Any]:
        """Two steps, each on its own, after every other prune: chat requests left open by a
        stopped worker are closed (worker.chat_reclaim), then the chat's retention
        (worker.prune_chat, HUB_CHAT_KEEP_DAYS). They run with chat off too, so turns never outlive
        their retention after chat is switched off. Each records `ok`, `absent` (the chat
        functions are not installed) or `failed` (logged) and never raises: a chat problem cannot
        fail the night's prune step. Counts only."""
        keep = self.chat_settings.keep_days
        out: dict[str, Any] = {"chat_keep_days": keep}
        reclaimed, out["chat_reclaim"] = self._chat_step("chat reclaim", self.chat_store.reclaim)
        pruned, out["chat_prune"] = self._chat_step(
            "chat prune", lambda conn: self.chat_store.prune(conn, keep)
        )
        for k in ("chat_request", "chat_user_day", "chat_usage"):
            out[k] = int(pruned.get(k, 0) or 0)
        out["chat_failed"] = int(reclaimed.get("failed", 0) or 0)
        out["chat_expired"] = int(reclaimed.get("expired", 0) or 0)
        # the transcript store's retention and trim (worker.prune_chat_tx), last and on its own; like
        # the chat steps it runs whatever HUB_CHAT and HUB_CHAT_TX say, so stored transcripts never
        # outlive their retention after a switch-off (absent: the function is not installed)
        tx, out["chat_tx_prune"] = self._chat_step(
            "chat transcript prune", lambda conn: DbTxStore().prune(conn, MASK_VERSION)
        )
        out["chat_tx_pruned"] = {
            k: int(v) for k, v in tx.items() if isinstance(v, int) and not isinstance(v, bool)
        }
        # the call list's "Called" ticks (worker.prune_call_list: older than 7 days), last and on its
        # own, guarded like the chat steps and run whatever the chat switches say (absent: the
        # function is not installed)
        ticks, out["call_list_prune"] = self._chat_step(
            "call list prune", self.prune_call_list, absent="worker.prune_call_list is not installed"
        )
        out["call_list_done"] = int(ticks.get("call_list_done", 0) or 0)
        # the lead loads' requests (worker.lead_load_reclaim, worker.prune_lead_load), guarded the same
        # way and run whatever HUB_LEAD_LOAD says (absent: the functions are not installed)
        loads, out["lead_load_prune"] = self._chat_step(
            "lead load prune", self.prune_lead_load, absent="the lead load functions are not installed"
        )
        out["lead_load_request"] = int(loads.get("lead_load_request", 0) or 0)
        out["lead_load_keep_days"] = self.lead_load_settings.keep_days
        if out["chat_prune"] == "ok":
            log.info("chat prune: %d requests, %d user days, %d usage days deleted (kept %d days)",
                     out["chat_request"], out["chat_user_day"], out["chat_usage"], keep)  # fmt: skip
        return out

    def prune_call_list(self, conn: psycopg.Connection) -> dict[str, Any]:
        """worker.prune_call_list(): deletes the call list's ticks of IST days more than 7 days ago."""
        with transaction(conn):
            row = conn.execute("select worker.prune_call_list()").fetchone()
        got = None if row is None else row[0]
        return dict(got) if isinstance(got, dict) else {}

    def _reclaim_lead_loads(self, conn: psycopg.Connection) -> dict[str, Any]:
        with transaction(conn):
            row = conn.execute("select worker.lead_load_reclaim(%s)", [LEAD_LOAD_EXPIRE_HOURS]).fetchone()
        got = None if row is None else row[0]
        return dict(got) if isinstance(got, dict) else {}

    def prune_lead_load(self, conn: psycopg.Connection) -> dict[str, Any]:
        """worker.lead_load_reclaim (requests a stopped worker left open expire), then
        worker.prune_lead_load: finished requests older than HUB_LEAD_LOAD_KEEP_DAYS go, and with them
        a loaded lead's keep reason (the removal step runs after this one)."""
        with transaction(conn):
            conn.execute("select worker.lead_load_reclaim(%s)", [LEAD_LOAD_EXPIRE_HOURS])
            keep = self.lead_load_settings.keep_days
            row = conn.execute("select worker.prune_lead_load(%s)", [keep]).fetchone()
        got = None if row is None else row[0]
        return dict(got) if isinstance(got, dict) else {}

    def _chat_step(
        self,
        name: str,
        call: Callable[[Any], dict[str, Any]],
        absent: str = "the chat functions are not installed",
    ) -> tuple[dict[str, Any], str]:
        """One guarded database call on its own connection: (its counts, ok/absent/failed). `absent`
        says what is missing when the function does not exist."""
        try:
            with self.connect() as conn:
                return call(conn), "ok"
        except (pg_errors.UndefinedFunction, pg_errors.InsufficientPrivilege):
            log.info("%s: skipped, %s", name, absent)
            return {}, "absent"
        except Exception:
            log.error("%s: failed; the other steps are not affected", name, exc_info=True)
            return {}, "failed"

    def export_app_tables(self) -> dict[str, Any]:
        export = self.sources.exports
        if export is None:
            log.info("export: not configured (no exports in sources.json); nothing written")
            return {"skipped": "not configured"}
        r = export.run(self.connect, Timeouts.from_settings(self.db, facts=True))
        if r.failed:
            raise ExportFailed("export: failed tables: " + ",".join(r.failed))
        return {"rows": sum(r.rows.values()), "tables": len(r.rows), "copies_deleted": r.copies_deleted,
                "access_log_rows": r.rows.get("access_log", 0), "access_log_last_id": r.access_log_last_id}

    def housekeeping(self) -> list[tuple[str, Callable[[], object]]]:
        return default_housekeeping(
            {
                "late_transcript_sweep": self.sweep,
                "reconciliation": self.recheck,
                "approach_stat": self.approach_stats,
                "persona_stat": self.persona_stats,
                "access_check": self.access_check,
                "quality_audit": self.quality_audit,
                "prune_history": self.prune,
                "archive_mirror": self.archive_mirror,
                "retire_leads": self.retire_leads,
                "export_app_tables": self.export_app_tables,
            }
        )

    def archive_mirror(self) -> dict[str, Any]:
        """The nightly mirror of finished analysis to the warehouse archive (hub_worker.archive.mirror):
        off does nothing; dry_run builds and counts the documents and sends nothing; on sends the changed
        leads in load jobs and marks them, or says "not configured" without the key or the archive
        object of the private sources file."""
        return run_archive_mirror(self.connect, self.archive_settings, self.sources.archive)

    def retire_leads(self) -> dict[str, Any]:
        """Keep only working leads (hub_worker.retention.step): with HUB_RETENTION_MODE on, quiet
        leads that were never analysed are deleted in capped batches; with
        HUB_RETENTION_ANALYSED_MODE on, then the quiet analysed leads whose current analysis the
        archive provably holds; then the India ids with no lead; dry_run only counts; off does
        nothing."""
        tables = self.sources.archive
        return run_retention(
            self.connect,
            self.facts_settings.retention,
            reader=self.sources.archive_reader,
            archive_check=None if tables is None else tables.expiry_problem,
        )

    def record_housekeeping(
        self, steps: list[tuple[str, Callable[[], object]]]
    ) -> list[tuple[str, Callable[[], object]]]:
        """Wrap the steps so the night's run is written to sync_run (lane housekeeping), with the
        failed steps and each step's counts."""
        failed: list[str] = []
        counts: dict[str, Any] = {}
        state: dict[str, int] = {}

        def start() -> None:
            with self.connect() as conn, transaction(conn):
                state["run_id"] = bookkeeping.start_run(conn, "housekeeping")

        def finish() -> None:
            if "run_id" not in state:
                return  # the run could not even be opened; the log says why
            with self.connect() as conn, transaction(conn):
                bookkeeping.finish_run(
                    conn, state["run_id"], ok=not failed, rows={"failed_steps": failed, "steps": counts},
                    error=None if not failed else "failed steps: " + ",".join(failed),
                )  # fmt: skip

        def wrap(name: str, fn: Callable[[], object]) -> Callable[[], object]:
            def run() -> object:
                try:
                    out = fn()
                except Exception as exc:
                    failed.append(name)
                    counts[name] = {"error": bookkeeping.describe_exception(exc)}
                    raise
                if isinstance(out, dict):
                    counts[name] = out
                return out

            return run

        return [("open_run", start), *((n, wrap(n, f)) for n, f in steps), ("close_run", finish)]


def _use_guard(runner: Any, guard: LimitGuard | None) -> None:
    use = getattr(runner, "use_guard", None)
    if guard is not None and callable(use):
        use(guard)


def _no_reader() -> LimitReading:
    raise LimitUnreadable("no_reader")  # a model without limit readings: fail closed


class AccessCheckFailed(RuntimeError):
    """The nightly access check found users whose two counts differ (already recorded)."""


class ExportFailed(RuntimeError):
    """One or more tables of the nightly export failed (the others ran)."""
