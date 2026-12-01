"""`python -m hub_worker`: the worker process (design 7.12).

Modes:
  (none)           run the scheduler with the design 7.12 loops and serve /healthz
  --housekeeping   run the nightly list once and exit
  --check          check settings and private content, then exit

Before anything runs, the settings and the private content are checked; a missing or invalid
setting stops the process with exit code 2 and a message naming it. Required beyond the
defaults: HUB_LOG_SALT (16 characters or more, so log references stay stable across restarts),
every private file in HUB_PRIVATE_DIR, and the name model when HUB_MASK_REQUIRE_NER is on.

The loop bodies are placeholders until the database tasks replace them: nothing here opens a
database, calls BigQuery or runs the model.
"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from hub_worker.config import ConfigError, Settings, load_settings
from hub_worker.extraction.prompt import PromptBuilder
from hub_worker.extraction.taxonomy import SummaryTerms, Taxonomy
from hub_worker.health import HealthServer
from hub_worker.logs import configure_logging, get_logger
from hub_worker.masking import MaskWords, load_spacy
from hub_worker.persona import PersonaRules
from hub_worker.private_content import PrivateContentError
from hub_worker.scheduler import Scheduler, WorkWindow, default_housekeeping, default_loops, run_housekeeping
from hub_worker.status_map import StatusMap

log = get_logger("hub_worker")

MIN_SALT_CHARS = 16
EXIT_CONFIG = 2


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
    mode.add_argument("--check", action="store_true", help="check settings and private content, then exit")
    return p


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    clock: Callable[[], float] = time.time,
    spacy_loader: Callable[[str], tuple[Any, str]] = load_spacy,
) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = load_settings(env)
        startup_check(settings, spacy_loader=spacy_loader)
    except (ConfigError, PrivateContentError) as e:
        print(f"hub-worker: refusing to start: {e}", file=sys.stderr)
        return EXIT_CONFIG
    configure_logging(settings.log_level, settings.log_salt)

    if args.check:
        log.info("settings and private content are valid")
        return 0
    if args.housekeeping:
        return run_housekeeping(default_housekeeping())

    scheduler = Scheduler(
        default_loops(settings),
        WorkWindow(settings.work_start, settings.work_stop),
        clock=clock,
        drain_s=settings.drain_timeout_s,
    )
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
        print(
            f"hub-worker: refusing to start: cannot serve /healthz on "
            f"{settings.health_host}:{settings.health_port}",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    restore = install_signal_handlers(scheduler.request_stop)
    try:
        return scheduler.run()
    finally:
        restore()
        health.stop()


if __name__ == "__main__":
    raise SystemExit(main())
