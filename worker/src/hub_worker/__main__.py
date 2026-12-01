"""`python -m hub_worker`: the worker process (design 7.12).

Modes:
  (none)           take the single-instance lock, close runs a dead process left open, run the
                   scheduler with the design 7.12 loops and serve /healthz
  --housekeeping   take the lock, run the nightly list once and exit
  --check          check settings, private content and that the database answers, then exit;
                   runs nothing, takes no lock, calls no model and no BigQuery

Before anything runs, the settings and the private content are checked; a missing or invalid
setting stops the process with exit code 2 and a message naming it. Required beyond the
defaults: HUB_LOG_SALT (16 characters or more, so log references stay stable across restarts),
every private file in HUB_PRIVATE_DIR, the name model when HUB_MASK_REQUIRE_NER is on,
HUB_DATABASE_URL (and HUB_DATABASE_SESSION_URL behind a transaction pooler), and the transcript
source settings (HUB_BQ_PROJECT, HUB_BQ_TRANSCRIPT_TABLE). A database that cannot be reached
gives exit code 3. When another worker process already holds the lock, this one exits with 0.
"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import psycopg

from hub_worker.config import ConfigError, Settings, load_settings
from hub_worker.db import SingleInstanceLock, connect_from, load_db_settings, transaction
from hub_worker.db.settings import DbSettings
from hub_worker.extraction.prompt import PromptBuilder
from hub_worker.extraction.taxonomy import SummaryTerms, Taxonomy
from hub_worker.health import HealthServer
from hub_worker.logs import configure_logging, get_logger
from hub_worker.masking import MaskWords, load_spacy
from hub_worker.persona import PersonaRules
from hub_worker.private_content import PrivateContentError
from hub_worker.scheduler import Scheduler, WorkWindow, run_housekeeping
from hub_worker.service import Service, Sources
from hub_worker.status_map import StatusMap

log = get_logger("hub_worker")

MIN_SALT_CHARS = 16
EXIT_CONFIG = 2
EXIT_UNREACHABLE = 3

SourcesFactory = Callable[[Settings, Mapping[str, str] | None], Sources]


def startup_check(settings: Settings, *, spacy_loader: Callable[[str], tuple[Any, str]] = load_spacy) -> None:
    """Raise ConfigError listing every problem that must stop the process from starting."""
    problems: list[str] = []
    if not settings.log_salt or len(settings.log_salt) < MIN_SALT_CHARS:
        problems.append(f"HUB_LOG_SALT must be set to at least {MIN_SALT_CHARS} characters")
    d = settings.private_dir
    loaders: tuple[Callable[[], object], ...] = (
        lambda: StatusMap.load(d),
        lambda: PersonaRules.load(d),
        lambda: Taxonomy.load(d),
        lambda: SummaryTerms.load(d),
        lambda: MaskWords.load(d),
        lambda: PromptBuilder.load(settings),
    )
    for load in loaders:
        try:
            load()
        except PrivateContentError as e:
            problems.append(str(e))
    if settings.mask_require_ner:
        nlp, note = spacy_loader(settings.spacy_model)
        if nlp is None:
            problems.append(f"HUB_MASK_REQUIRE_NER is on but name detection is not available ({note})")
    if problems:
        raise ConfigError("; ".join(problems))


def default_sources(settings: Settings, env: Mapping[str, str] | None) -> Sources:
    """The real transcript source on BigQuery (its library is imported only when first queried).
    No real facts source exists yet, so the facts loop reports itself as not configured."""
    from hub_worker.sources.bigquery import BigQueryTranscriptSource
    from hub_worker.sources.settings import load_bigquery_settings

    return Sources(transcripts=BigQueryTranscriptSource(load_bigquery_settings(env)))


def check_database(db: DbSettings) -> None:
    """Both connections answer as the worker role and the worker views are reachable. Raises
    psycopg.Error otherwise. Writes nothing."""
    with connect_from(db) as conn, transaction(conn):
        conn.execute("select 1 from worker.analysis_job limit 1").fetchall()
        conn.execute("select 1 from worker.lead limit 1").fetchall()
    if db.session_url != db.database_url:
        with connect_from(db, session=True) as conn:
            conn.execute("select 1").fetchone()


def install_signal_handlers(stop: Callable[[], None]) -> Callable[[], None]:
    """SIGTERM and SIGINT request a graceful stop. Returns a function that restores the old handlers."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous: dict[int, Any] = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        previous[sig] = signal.signal(sig, lambda signum, frame: stop())

    def restore() -> None:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    return restore


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hub_worker", description="Persona Hub worker")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--housekeeping", action="store_true", help="run the nightly list once and exit")
    mode.add_argument(
        "--check", action="store_true", help="check settings, private content and the database, then exit"
    )
    return p


def _refuse(message: str, code: int) -> int:
    print(f"hub-worker: refusing to start: {message}", file=sys.stderr)
    return code


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    clock: Callable[[], float] = time.time,
    spacy_loader: Callable[[str], tuple[Any, str]] = load_spacy,
    sources_factory: SourcesFactory = default_sources,
) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = load_settings(env)
        startup_check(settings, spacy_loader=spacy_loader)
        db = load_db_settings(env)
        sources = sources_factory(settings, env)
    except (ConfigError, PrivateContentError) as e:
        return _refuse(str(e), EXIT_CONFIG)
    configure_logging(settings.log_level, settings.log_salt)

    if args.check:
        try:
            check_database(db)
        except psycopg.Error as e:
            return _refuse(
                f"the database cannot be reached as the worker ({type(e).__name__})", EXIT_UNREACHABLE
            )
        log.info("settings, private content and the database are fine")
        return 0

    lock = SingleInstanceLock(db.session_url, application_name="hub-worker-lock")
    try:
        if not lock.acquire():
            log.info("another worker process holds the single-instance lock; exiting")
            return 0
    except psycopg.Error as e:
        return _refuse(f"the database cannot be reached for the lock ({type(e).__name__})", EXIT_UNREACHABLE)
    try:
        service = Service(settings, db, sources, env=env, nlp_loader=spacy_loader)
        closed = service.close_interrupted_runs()
        if closed:
            log.warning("closed %d runs a stopped process left open", closed)
        if args.housekeeping:
            return run_housekeeping(service.record_housekeeping(service.housekeeping()))

        scheduler = Scheduler(
            service.loops(),
            WorkWindow(settings.work_start, settings.work_stop),
            clock=clock,
            drain_s=settings.drain_timeout_s,
            on_drain_timeout=service.runner.abort,
        )
        service.lock_alive = lock.is_held
        service.on_lock_lost = scheduler.request_stop
        health = HealthServer(
            settings.health_host,
            settings.health_port,
            scheduler.heartbeats,
            clock=clock,
            max_age_s=settings.heartbeat_stale_s,
        )
        try:
            health.start()
        except OSError:
            return _refuse(
                f"cannot serve /healthz on {settings.health_host}:{settings.health_port}", EXIT_CONFIG
            )
        restore = install_signal_handlers(scheduler.request_stop)
        try:
            return scheduler.run()
        finally:
            restore()
            health.stop()
    except psycopg.OperationalError as e:
        return _refuse(f"the database cannot be reached ({type(e).__name__})", EXIT_UNREACHABLE)
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
