"""`python -m hub_worker`: the worker process (design 7.12).

Modes:
  (none)           take the single-instance lock, close runs a dead process left open, run the
                   scheduler with the design 7.12 loops and serve /healthz
  --housekeeping   take the lock, run the nightly list once and exit
  --check          check settings, private content and that the database answers, say which
                   sources are configured (never their names), when the facts sync runs, and the
                   BigQuery day account (both allowances and today's bytes, read from
                   sync_state) and the model's weekly limit floor with the saved reading (one
                   line, read from sync_state), the lead chat (on or off, its caps, the
                   prompt version), the caption transcripts' mode and limits
                   (hub_worker.captions) and the lead loads (HUB_LEAD_LOAD: on or off, its caps,
                   and a line when HUB_SWEEP_DAYS reaches a loaded lead's old calls), then exit;
                   runs nothing, writes nothing, takes no lock, calls no model and no BigQuery
  --poll-dry-run   print what one transcript detect poll and the nightly sweep would scan, from
                   BigQuery dry runs only (no data read, nothing billed or counted), and the
                   day's polls at that size; needs only the BigQuery and working-hours settings
  --backfill-facts take the lock and load people, leads, calls and activity for the last
                   --months (default 6) through the facts sync, in batches of --batch-days
                   (default 31), resuming an unfinished backfill; --restart starts it again;
                   --dry-run prints the bytes the queries would scan and runs nothing
  --archive-init   create the warehouse archive's snapshot table, erased-ids table and latest view
                   from the code's schema when they do not exist and HUB_BQ_ARCHIVE_CREDENTIALS may
                   create them (a no-op when they exist; a message, exit 1, when the key may not);
                   needs the `archive` object of the private sources file; never prints a name
  --restore-lead ID  put back the archived analysis of one stored lead whose restore is pending or
                   failed, from the warehouse archive (hub_worker.archive.restore); refused while the
                   lead has any analysis; counts its archive bytes per process; prints codes and
                   counts only; never reads a transcript and never runs a model
  --restore-drop ID  give up the failed or partial restore of one stored lead: its removal record
                   and text-free exchanges are deleted (the archive row stays); prints the state,
                   the reason and the counts given up; refused for any other record
  --load-dials     (HUB_FACTS_DIALS=on only) take the lock and load every lead's dials without
                   a call row from the retention cutoff (HUB_FACTS_DIALS_KEEP_DAYS) into
                   lead_dial, one source query and one transaction per --chunk-leads leads
                   (default 20000; about 400 MB of memory a chunk, fewer leads use less),
                   resuming an unfinished load; --restart loads again (the page shows the stored
                   calls only until it finishes); --dry-run prints the bytes and runs nothing

Before anything runs, the settings and the private content are checked; a missing or invalid
setting stops the process with exit code 2 and a message naming it. Required beyond the
defaults: HUB_LOG_SALT (16 characters or more, so log references stay stable across restarts),
every private file in HUB_PRIVATE_DIR, the name model when HUB_MASK_REQUIRE_NER is on,
HUB_DATABASE_URL (and HUB_DATABASE_SESSION_URL behind a transaction pooler), and the transcript
source settings (HUB_BQ_PROJECT, HUB_BQ_TRANSCRIPT_TABLE), and with HUB_CHAT=on the weekly limit
floor (hub_worker.chat.settings). With HUB_CHAT=on and no usable chat prompt the worker starts with
chat disabled and /healthz warns; `--check` reports it and exits 2. With HUB_CHAT_TX=on too,
`--check` prints one more line (prompt v2, the transcript store's size, chat's BigQuery allowance
today) and exits 2 when prompt v2 cannot be used. The facts source is used when the
private directory also holds `sources.json`; without it the facts loop says "not configured".
A database that cannot be reached gives exit code 3. When another worker process already holds
the lock, this one exits with 0 (a backfill or a dials load exits with 4: it did not run). A
backfill batch or a dials load chunk that fails gives exit code 1.
"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from hub_worker.captions.settings import load_caption_settings
from hub_worker.config import ConfigError, Settings, facts_times, load_settings
from hub_worker.db import SingleInstanceLock, Timeouts, connect_from, load_db_settings, transaction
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
EXIT_BUSY = 4  # a backfill or dials load found another worker process holding the lock and did not run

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


def build_day_account(
    env: Mapping[str, str] | None, *, chat: bool = False, archive: bool = False, lookup: bool = False
) -> Any:
    """The long-running worker's BigQuery day account (sources.bq_day): the facts and the
    transcript allowances of one IST day, saved in sync_state after every query that used bytes
    and read back at start. With `chat` (the lead chat's transcripts on) it also holds chat's own
    allowance (HUB_BQ_CHAT_DAY_MAX_BYTES); with `archive` (the private sources file names the
    archive) the archive read-back's (HUB_BQ_DAY_ARCHIVE_MAX_BYTES); with `lookup` (HUB_LEAD_LOAD
    on) the lead loads' (HUB_BQ_DAY_LOOKUP_MAX_BYTES). Nothing connects until it is first read or
    saved."""
    from hub_worker.db import connect_from, load_db_settings
    from hub_worker.retention.settings import load_archive_read_limits
    from hub_worker.sources.bq_day import ARCHIVE, CHAT, LOOKUP, DayAccount, SyncStateStore
    from hub_worker.sources.settings import chat_day_max_bytes, load_day_limits, lookup_day_max_bytes
    from hub_worker.workdays import IST

    db = load_db_settings(env)
    limits = load_day_limits(env)
    if chat:
        limits[CHAT] = chat_day_max_bytes(env)
    if archive:
        limits[ARCHIVE] = load_archive_read_limits(env)[0]
    if lookup:
        limits[LOOKUP] = lookup_day_max_bytes(env)
    return DayAccount(limits, SyncStateStore(lambda: connect_from(db)), zone=IST)


def build_facts_source(
    settings: Settings, env: Mapping[str, str] | None, account: Any | None = None
) -> Any | None:
    """The real facts source on BigQuery when the private directory holds `sources.json`, else
    None. Its runner keeps the byte account: the per-query cap, and the long-running worker's
    per-day allowance (`HUB_BQ_DAY_MAX_BYTES`, counted from midnight IST): with `account`, the
    `facts` allowance of the shared day account, which a restart keeps. A one-shot command
    switches it to a per-process total (`use_process_cap`). The BigQuery library is imported
    only when the first query runs."""
    from hub_worker.sources.bigquery_facts import BigQueryFactsSource
    from hub_worker.sources.bq_runner import BigQueryRunner, LazyGoogleClient
    from hub_worker.sources.facts_config import load_facts_sources
    from hub_worker.sources.settings import load_bq_connection, load_facts_query_settings
    from hub_worker.workdays import IST

    config = load_facts_sources(settings.private_dir)
    if config is None:
        return None
    conn = load_bq_connection(env)
    limits = load_facts_query_settings(env)
    client = LazyGoogleClient(conn.project, conn.credentials_path, conn.location)
    runner = BigQueryRunner(
        client, conn.location, limits.max_bytes_per_query, limits.max_bytes_day, day_zone=IST,
        account=account, kind="facts",
    )  # fmt: skip
    return BigQueryFactsSource(config, runner, limits)


def build_lookup_source(settings: Settings, env: Mapping[str, str] | None, account: Any) -> Any | None:
    """The lead loads' source (sync.lead_load): the facts source's own queries (`lookup_leads`,
    `lookup_calls`) on a runner that counts ONLY against the day account's `lookup` allowance
    (HUB_BQ_DAY_LOOKUP_MAX_BYTES), with the facts queries' per-query cap, and a client that lets
    each call wait at most `sync.lead_load.READ_TIMEOUT_S`. None without `sources.json`."""
    from hub_worker.sources.bigquery_facts import BigQueryFactsSource
    from hub_worker.sources.bq_day import LOOKUP
    from hub_worker.sources.bq_runner import BigQueryRunner, LazyGoogleClient
    from hub_worker.sources.facts_config import load_facts_sources
    from hub_worker.sources.settings import load_bq_connection, load_facts_query_settings
    from hub_worker.sync.lead_load import READ_TIMEOUT_S
    from hub_worker.workdays import IST

    config = load_facts_sources(settings.private_dir)
    if config is None:
        return None
    conn = load_bq_connection(env)
    limits = load_facts_query_settings(env)
    client = LazyGoogleClient(conn.project, conn.credentials_path, conn.location, timeout_s=READ_TIMEOUT_S)
    runner = BigQueryRunner(
        client, conn.location, limits.max_bytes_per_query, account.limit(LOOKUP), day_zone=IST,
        account=account, kind=LOOKUP, keep_stats=False,
    )  # fmt: skip
    return BigQueryFactsSource(config, runner, limits)


def build_transcript_source(env: Mapping[str, str] | None, account: Any | None = None) -> Any:
    """The real transcript source on BigQuery. With `account` its runner counts every read
    against the day account's `transcripts` allowance (HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES);
    without it, per process (HUB_BQ_TOTAL_MAX_BYTES)."""
    from hub_worker.sources.bigquery import BigQueryTranscriptSource
    from hub_worker.sources.bq_runner import BigQueryRunner, LazyGoogleClient
    from hub_worker.sources.settings import load_bigquery_settings
    from hub_worker.workdays import IST

    s = load_bigquery_settings(env)
    mode = load_caption_settings(env).mode  # rows without a transcript id (hub_worker.captions)
    if account is None:
        return BigQueryTranscriptSource(s, captions_mode=mode)
    runner = BigQueryRunner(
        LazyGoogleClient(s.project, s.credentials_path, s.location), s.location, s.max_bytes_billed,
        s.max_bytes_day, day_zone=IST, account=account, kind="transcripts", keep_stats=False,
    )  # fmt: skip
    return BigQueryTranscriptSource(s, runner=runner, captions_mode=mode)


def build_chat_transcript_source(env: Mapping[str, str] | None, account: Any, chat: Any) -> Any:
    """The lead chat's transcript source for fills: the same BigQuery table and query as the
    analysis' text fetches, on its own runner that counts ONLY against the day account's `chat`
    allowance (HUB_BQ_CHAT_DAY_MAX_BYTES). Per-query cap: HUB_CHAT_TX_QUERY_MAX_BYTES, never above
    HUB_BQ_MAX_BYTES_BILLED; no poll reserve (chat's allowance has no polls); each query's result is
    waited for at most HUB_CHAT_TX_FETCH_TIMEOUT_S."""
    from hub_worker.sources.bigquery import BigQueryTranscriptSource
    from hub_worker.sources.bq_day import CHAT
    from hub_worker.sources.bq_runner import BigQueryRunner, LazyGoogleClient
    from hub_worker.sources.settings import load_bigquery_settings
    from hub_worker.workdays import IST

    s = replace(load_bigquery_settings(env), poll_reserve_bytes=0)
    client = LazyGoogleClient(s.project, s.credentials_path, s.location, timeout_s=chat.tx_fetch_timeout_s)
    runner = BigQueryRunner(
        client, s.location, min(chat.tx_query_max_bytes, s.max_bytes_billed), account.limit(CHAT),
        day_zone=IST, account=account, kind=CHAT, keep_stats=False,
    )  # fmt: skip
    return BigQueryTranscriptSource(s, runner=runner)


def chat_tx_on(settings: Settings) -> bool:
    """The lead chat and its call transcripts are both switched on (HUB_CHAT, HUB_CHAT_TX)."""
    c = settings.chat
    return c is not None and c.on and c.tx_on


def use_process_cap(source: Any, max_bytes_total: int) -> None:
    """A one-shot command (the facts backfill) counts its bytes per process, against
    `HUB_BQ_TOTAL_MAX_BYTES`, not against the long-running worker's per-day allowance."""
    switch = getattr(getattr(source, "runner", None), "use_process_cap", None)
    if callable(switch):
        switch(max_bytes_total)


def default_sources(settings: Settings, env: Mapping[str, str] | None) -> Sources:
    """The real transcript source on BigQuery and, when `sources.json` is present, the real facts
    source (libraries imported only when first queried), both counting against one day account
    (`build_day_account`). Without `sources.json` the facts loop reports itself as not
    configured."""
    from hub_worker.app_export import build_export
    from hub_worker.archive.config import load_archive_config
    from hub_worker.sync.settings import load_lead_load_settings

    tx = chat_tx_on(settings)
    archive_config = load_archive_config(settings.private_dir)
    loads = load_lead_load_settings(env).on
    account = build_day_account(env, chat=tx, archive=archive_config is not None, lookup=loads)
    return Sources(
        transcripts=build_transcript_source(env, account),
        facts=build_facts_source(settings, env, account),
        exports=build_export(settings.private_dir, env),
        bq_day=account,
        chat_transcripts=build_chat_transcript_source(env, account, settings.chat) if tx else None,
        archive=build_archive(settings, env),
        archive_reader=build_reader(archive_config, env, account),
        lead_lookup=build_lookup_source(settings, env, account) if loads else None,
        lead_archive_reader=build_lead_archive_reader(archive_config, env, account) if loads else None,
    )


def build_reader(config: Any | None, env: Mapping[str, str] | None, account: Any | None) -> Any | None:
    """The archive's read-back queries (hub_worker.archive.reader) on the read key, counted against
    `account`'s archive allowance, whenever the private sources file names the archive (whatever
    HUB_ARCHIVE_MODE says: a lead removed with its analysis must still be restorable); else None.
    With no account (a one-shot command) the reads count per process against the per-query cap.
    Nothing connects until the first query."""
    if config is None:
        return None
    from hub_worker.archive.reader import ArchiveReader, build_archive_reader
    from hub_worker.retention.settings import load_archive_read_limits
    from hub_worker.sources.bq_day import ARCHIVE
    from hub_worker.sources.bq_runner import BigQueryRunner, LazyGoogleClient
    from hub_worker.sources.settings import load_bq_connection

    query = load_archive_read_limits(env)[1]
    if account is not None:
        return build_archive_reader(config.table, query, env, account)
    conn = load_bq_connection(env)
    client = LazyGoogleClient(conn.project, conn.credentials_path, conn.location)
    return ArchiveReader(BigQueryRunner(client, conn.location, query, query, kind=ARCHIVE), config.table)


def build_lead_archive_reader(config: Any | None, env: Mapping[str, str] | None, account: Any) -> Any | None:
    """The lead loads' own archive reader (sync.lead_load's restore of a loaded lead): the same queries
    and allowance as `build_reader`, but each call waits at most `sync.lead_load.READ_TIMEOUT_S`, as
    it runs while the facts lock is held. None without the `archive` object."""
    if config is None:
        return None
    from hub_worker.archive.reader import build_archive_reader
    from hub_worker.retention.settings import load_archive_read_limits
    from hub_worker.sync.lead_load import READ_TIMEOUT_S

    query = load_archive_read_limits(env)[1]
    return build_archive_reader(config.table, query, env, account, timeout_s=READ_TIMEOUT_S)


def build_archive(settings: Settings, env: Mapping[str, str] | None, writer: Any | None = None) -> Any | None:
    """The warehouse archive's tables and writer (hub_worker.archive) when the private sources file
    has the `archive` object and HUB_BQ_ARCHIVE_CREDENTIALS is set; else None (the mirror is then
    "not configured"). The writer runs load jobs in HUB_BQ_PROJECT and HUB_BQ_LOCATION with that key;
    nothing connects until the first load. With HUB_ARCHIVE_MODE off nothing of the archive is read or
    checked (None); otherwise a wrong `archive` object or setting raises."""
    from hub_worker.archive.config import load_archive_config
    from hub_worker.archive.writer import ArchiveTables, GoogleArchiveWriter
    from hub_worker.retention.settings import load_archive_settings
    from hub_worker.sources.settings import load_bq_connection

    archive = load_archive_settings(env)
    if archive.mode == "off":
        return None
    config = load_archive_config(settings.private_dir)
    if config is None or archive.credentials_path is None:
        return None
    if writer is None:
        conn = load_bq_connection(env)
        writer = GoogleArchiveWriter(conn.project, archive.credentials_path, conn.location)
    return ArchiveTables(config, writer)


def describe_archive(settings: Settings, env: Mapping[str, str] | None, db: DbSettings | None = None) -> str:
    """`--check`: whether the archive is configured, its mode and limits (no table name), and, read
    from the last mirror night in sync_state (no BigQuery call), whether the snapshot table was
    found with a table or partition expiration. Read only."""
    from hub_worker.archive.config import load_archive_config
    from hub_worker.retention.settings import archive_check_line, load_archive_settings

    try:
        has_object = load_archive_config(settings.private_dir) is not None
        line = archive_check_line(load_archive_settings(env, check_all=True), has_object)
    except (ConfigError, PrivateContentError) as e:
        return f"archive: settings invalid ({e})"
    if db is None:
        return line
    try:
        with connect_from(db) as conn, transaction(conn):
            row = conn.execute(
                "select detail -> 'night' ->> 'failed' from worker.sync_state"
                " where lane = 'housekeeping' and source = 'archive_mirror'"
            ).fetchone()
    except psycopg.Error:
        return line
    if row is not None and row[0] == "ArchiveExpiring":
        line += (
            "; the last night found a table or partition EXPIRATION on the snapshot table: the mirror "
            "and the removal of analysed leads refuse to run until the owner removes it"
        )
    return line


def archive_init(
    settings: Settings,
    env: Mapping[str, str] | None,
    *,
    writer: Any | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """`--archive-init`: create the archive's tables and view when missing (hub_worker.archive.writer).
    Exit 2 when the archive is not configured, 1 when the key may not create them or a call fails."""
    from hub_worker.archive.config import load_archive_config
    from hub_worker.archive.writer import GoogleArchiveWriter, init_archive
    from hub_worker.retention.settings import load_archive_settings
    from hub_worker.sources.settings import load_bq_connection

    try:
        archive = load_archive_settings(env, check_all=True)
        config = load_archive_config(settings.private_dir)
        if config is None or archive.credentials_path is None:
            out("archive init: not configured (needs HUB_BQ_ARCHIVE_CREDENTIALS and the archive object of "
                "sources.json)")
            return EXIT_CONFIG
        if writer is None:
            conn = load_bq_connection(env)
            writer = GoogleArchiveWriter(conn.project, archive.credentials_path, conn.location)
    except (ConfigError, PrivateContentError) as e:
        out(f"archive init: settings invalid ({e})")
        return EXIT_CONFIG
    try:
        return init_archive(config, writer, out)
    except Exception as e:  # a message, never a traceback (the library's text may name a table)
        out(f"archive init FAILED ({type(e).__name__}); nothing else was changed")
        return 1


def describe_sources(sources: Sources) -> str:
    """Which sources are configured, without naming any table."""
    facts = sources.facts
    if facts is None:
        facts_text = "facts not configured (no sources.json)"
    else:
        describe = getattr(facts, "describe", None)
        d = describe() if callable(describe) else {}
        if d:
            lookup = "yes" if d.get("lookup") else "no"
            keep = f"; calls kept: {d['calls_keep']}" if d.get("calls_keep") else ""
            facts_text = (
                f"facts configured (people, leads, calls; CRM record lookup {lookup}; "
                f"activity sources {d.get('activity_sources', 0)}{keep})"
            )
        else:
            facts_text = "facts configured"
    exports = "export configured" if sources.exports is not None else "export not configured"
    return f"sources: transcripts configured; {facts_text}; {exports}"


def describe_facts_schedule(settings: Settings) -> str:
    """When the facts sync runs and when /healthz calls the facts lane stale (no names)."""
    times = ", ".join(t.strftime("%H:%M") for t in facts_times(settings))
    which = "HUB_FACTS_AT" if settings.facts_at else "every full hour, HUB_FACTS_AT unset"
    minutes = round(settings.health_facts_max_age_s / 60)
    return f"facts sync at {times} IST ({which}); facts_stale after {minutes} minutes without a good run"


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
    mode.add_argument(
        "--backfill-facts", action="store_true", help="load the facts for the last --months, in batches"
    )
    mode.add_argument(
        "--load-dials",
        action="store_true",
        help="load every lead's dials without a call row once (HUB_FACTS_DIALS=on), in chunks of leads",
    )
    mode.add_argument(
        "--archive-init",
        action="store_true",
        help="create the warehouse archive's tables and view when missing (needs the archive key and object)",
    )
    mode.add_argument(
        "--restore-lead",
        metavar="LEAD_ID",
        help="put back the archived analysis of one stored lead whose restore is pending or failed "
        "(refused while the lead has any analysis); reads the archive, never a transcript or a model",
    )
    mode.add_argument(
        "--restore-drop",
        metavar="LEAD_ID",
        help="give up the failed or partial restore of one stored lead: delete its removal record "
        "(prints what is given up; refused for any other record)",
    )
    mode.add_argument(
        "--poll-dry-run",
        action="store_true",
        help="print the bytes one transcript detect poll (and the nightly sweep) would scan; dry runs only",
    )
    p.add_argument("--months", type=int, default=6, help="backfill window in months (default 6)")
    p.add_argument("--batch-days", type=int, default=31, help="days of calls per backfill batch (default 31)")
    p.add_argument(
        "--restart", action="store_true", help="start the backfill (or the dials load) again from the start"
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="backfill or dials load: print the bytes it would scan, run nothing",
    )
    p.add_argument(
        "--chunk-leads",
        type=int,
        default=20_000,
        help="dials load: leads per source query and transaction, 1000 to 50000 (default 20000, "
        "about 400 MB of memory a chunk; 10000 halves it for twice the queries)",
    )
    return p


def describe_dials(env: Mapping[str, str] | None, db: DbSettings) -> str:
    """`--check`: whether the dials are kept, their limits, and the load state read from
    sync_state facts / dials (loaded, kept_from); never a lead id. Read only."""
    from hub_worker.sources.settings import load_facts_query_settings
    from hub_worker.sync.settings import load_facts_settings

    try:
        query, facts = load_facts_query_settings(env), load_facts_settings(env)
    except ConfigError as e:
        return f"dials: settings invalid ({e})"
    if not (query.dials and not query.call_keep.keeps_all):
        head = "dials: off"
    else:
        head = f"dials: on, keep {facts.dials_keep_days} days, max {facts.dials_max_per_lead} a lead"
    try:
        with connect_from(db) as conn, transaction(conn):
            row = conn.execute(
                "select detail from worker.sync_state where lane = 'facts' and source = 'dials'"
            ).fetchone()
    except psycopg.Error as e:
        return f"{head}; the load state could not be read ({type(e).__name__})"
    detail = dict(row[0] or {}) if row else {}
    loaded = "yes" if detail.get("loaded") is True else "no"
    return f"{head}; loaded {loaded}, kept from {detail.get('kept_from') or 'not set'}"


def describe_retention(env: Mapping[str, str] | None) -> str:
    """`--check`: the retention mode and its settings (hub_worker.retention.settings). Read only."""
    from hub_worker.retention.settings import check_line, load_retention_settings

    try:
        return check_line(load_retention_settings(env))
    except ConfigError as e:
        return f"retention: settings invalid ({e})"


def describe_restore(env: Mapping[str, str] | None, sources: Sources) -> str:
    """`--check`: the restore's mode and limits and whether the archive can be read back. Read only."""
    from hub_worker.retention.settings import load_restore_settings, restore_check_line

    try:
        return restore_check_line(load_restore_settings(env), sources.archive_reader is not None)
    except ConfigError as e:
        return f"restore: settings invalid ({e})"


def restore_lead(
    lead_id: str,
    db: DbSettings,
    sources: Sources,
    *,
    out: Callable[[str], None] = print,
) -> int:
    """`--restore-lead <id>`: the manual restore of one stored lead (hub_worker.archive.restore,
    `restore_one`). Its own per-process count of archive bytes (the per-query cap), the database
    function's advisory lock against the night's deletes. Exit 0 restored, 1 refused or failed, 2
    when the archive is not configured. Prints codes and counts, never lead data."""
    import re

    from hub_worker.archive.restore import restore_one

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", lead_id or ""):
        return _refuse("--restore-lead needs a lead id (letters, digits, - and _)", EXIT_CONFIG)
    reader = sources.archive_reader
    if reader is None:
        return _refuse("the archive is not configured (no archive object in sources.json)", EXIT_CONFIG)
    runner = getattr(reader, "runner", None)
    if runner is not None:  # a one-shot command: its own count, never the running worker's day account
        runner.use_process_cap(runner.max_bytes_per_query)
    try:
        with connect_from(db) as conn:
            got = restore_one(conn, reader, lead_id)
    except psycopg.Error as e:
        return _refuse(f"the database cannot be reached ({type(e).__name__})", EXIT_UNREACHABLE)
    result = got.get("result")
    if result == "restored":
        rows = ", ".join(f"{k} {got.get(k, 0)}" for k in ("lead_insight", "lead_persona", "call_analysis",
                                                          "lead_item", "objection_exchange", "advisor_factor",
                                                          "promise", "persona_events"))  # fmt: skip
        out(f"restore: restored ({rows}; calls missing {got.get('calls_missing', 0)}; "
            f"{'exact' if got.get('exact') else 'NOT exact'})")  # fmt: skip
        return 0
    if result == "partial":
        out("restore: nothing to do: the lead was restored partly before (its rows are in place; the record "
            "stays as partial and is replaced when the lead is removed again)")  # fmt: skip
        return 0
    out(f"restore: not restored ({result})")
    return 1


def restore_drop(lead_id: str, db: DbSettings, *, out: Callable[[str], None] = print) -> int:
    """`--restore-drop <id>`: give up the failed or partial restore of a STORED lead
    (hub_worker.archive.restore, `drop_one`). First prints what will be given up (state, reason,
    counts, archive day; never text or the id), then deletes its removal record and text-free
    exchanges. Exit 0 dropped, 1 refused."""
    import re

    from hub_worker.archive.restore import drop_one

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", lead_id or ""):
        return _refuse("--restore-drop needs a lead id (letters, digits, - and _)", EXIT_CONFIG)
    try:
        with connect_from(db) as conn:
            seen = drop_one(conn, lead_id, apply=False)
            if not seen.get("droppable"):
                out(f"restore drop: refused ({seen.get('reason')}); only a failed or partial restore of a "
                    "stored lead can be given up")  # fmt: skip
                return 1
            at = seen.get("archived_at")
            day = str(at)[:10] if at else "unknown"
            reason = seen.get("reason") or "none"
            out(f"restore drop: giving up a {seen.get('state')} restore (reason {reason}, "
                f"{seen.get('tries', 0)} tries, calls missing {seen.get('calls_missing')}, events skipped "
                f"{seen.get('events_skipped')}, {seen.get('exchanges', 0)} text-free exchanges, archive day "
                f"{day}); the archive row stays")  # fmt: skip
            got = drop_one(conn, lead_id)
    except psycopg.Error as e:
        return _refuse(f"the database cannot be reached ({type(e).__name__})", EXIT_UNREACHABLE)
    if not got.get("dropped"):
        out(f"restore drop: not dropped ({got.get('reason')}); the record changed meanwhile")
        return 1
    out("restore drop: the removal record is deleted")
    return 0


def describe_pod_mapping(sources: Sources, db: DbSettings) -> str:
    """`--check`: whether the pod mapping is read, its last good read and its health, and where
    teams come from, read from sync_state facts / pod_mapping (no name or label). Read only."""
    from hub_worker.sync.pods import check_line

    facts = sources.facts
    describe = getattr(facts, "describe", None)
    configured = bool((describe() if callable(describe) else {}).get("pod_mapping"))
    if not configured:
        return check_line(False, None)
    try:
        with connect_from(db) as conn, transaction(conn):
            row = conn.execute(
                "select detail from worker.sync_state where lane = 'facts' and source = 'pod_mapping'"
            ).fetchone()
    except psycopg.Error as e:
        return f"pod mapping: configured; its state could not be read ({type(e).__name__})"
    return check_line(True, dict(row[0] or {}) if row else None)


def describe_bq_day(sources: Sources) -> tuple[str, bool]:
    """`--check`: the day account's two allowances and today's bytes, read from sync_state
    (read only: nothing is saved, no BigQuery). (line, True when it could be read)."""
    from hub_worker.sources.bq_day import describe

    account = sources.bq_day
    if account is None:
        return "BigQuery day account: not configured", True
    if not account.load():
        return "BigQuery day account: could not be read from the database (sync_state facts / bq_day)", False
    return describe(account.snapshot()), True


def describe_model_limit(settings: Settings, db: DbSettings) -> str:
    """`--check`: the weekly limit floor and the saved reading, read from sync_state (analysis /
    model_limit; read only: nothing is saved, no model call)."""
    from hub_worker.model_limit import SyncStateGuardStore, describe

    try:
        stored = SyncStateGuardStore(lambda: connect_from(db), read_only=True).load()
    except (psycopg.Error, ValueError) as e:
        return (f"model weekly limit floor: {settings.model_floor_pct:g}%; the saved reading could not be "
                f"read ({type(e).__name__})")  # fmt: skip
    return describe(settings.model_floor_pct, stored)


def describe_chat(settings: Settings) -> str:
    """`--check`: whether the lead chat is on, its caps and its prompt version (no lead data)."""
    c = settings.chat
    if c is None or not c.on:
        return "chat: off (HUB_CHAT)"
    if c.prompt_problem is not None:
        return f"chat: on but DISABLED, the prompt is not usable ({c.prompt_problem})"
    from hub_worker.chat.prompt import ChatPrompt

    try:
        prompt = f"prompt {ChatPrompt.load(settings.private_dir).version} found"
    except PrivateContentError as e:
        prompt = f"prompt not usable ({e})"
    return (
        f"chat: on, slots {c.slots}, day {c.day_max}, user {c.user_day_max}, queue {c.queue_max}, "
        f"keep {c.keep_days} days, tool items {c.tool_items}, {prompt}"
    )


def describe_lead_load(env: Mapping[str, str] | None, sources: Sources) -> list[str]:
    """`--check`: the lead loads (HUB_LEAD_LOAD): on or off, the caps and whether their source is
    configured; plus a line when HUB_SWEEP_DAYS reaches a loaded lead's old calls (never an error).
    The database flag lead_load_roles decides who may ask; it is not read here."""
    from hub_worker.retention.settings import load_retention_settings
    from hub_worker.sync.settings import (
        lead_load_sweep_problem,
        load_lead_load_settings,
        load_poller_settings,
    )

    s = load_lead_load_settings(env)
    if not s.on:
        return ["lead load: off (HUB_LEAD_LOAD)"]
    source = "configured" if sources.lead_lookup is not None else "NOT configured (needs sources.json)"
    lines = [
        f"lead load: on, every {s.every_s:g} s, batch {s.batch}, day {s.day_max}, "
        f"per person {s.user_day_max}, kept {s.keep_days} days, release after {s.release_s} s; "
        f"source {source}"
    ]
    problem = lead_load_sweep_problem(load_retention_settings(env), load_poller_settings(env))
    if problem is not None:
        lines.append(f"lead load: warning: {problem}")
    return lines


def describe_chat_transcripts(settings: Settings, db: DbSettings, sources: Sources) -> tuple[str, bool]:
    """`--check`: the lead chat's call transcripts: on or off, prompt v2, the store's size and
    chat's BigQuery allowance today (read only; counts only). (line, False when prompt v2 cannot
    be used while HUB_CHAT_TX is on)."""
    c = settings.chat
    if c is None or not c.on or not c.tx_on:
        return "chat transcripts: off (HUB_CHAT_TX)", True
    if c.tx_problem is not None:
        return f"chat transcripts: on but NOT USED, prompt v2 is not usable ({c.tx_problem})", False
    from hub_worker.chat.prompt import ChatPrompt
    from hub_worker.chat.tx_store import DbTxStore
    from hub_worker.sources.bq_day import CHAT, gb

    parts = [f"prompt {ChatPrompt.load_v2(settings.private_dir).version} found"]
    try:
        with connect_from(db) as conn:
            stats = DbTxStore().stats(conn)
        calls = int(stats.get("calls") or 0)
        cap = stats.get("cap_mb")
        if not isinstance(cap, int | float) and isinstance(stats.get("cap_bytes"), int | float):
            cap = stats["cap_bytes"] / 1_048_576
        parts.append(f"store {calls} calls of {cap:g} MB cap" if isinstance(cap, int | float) else
                     f"store {calls} calls")  # fmt: skip
    except psycopg.errors.UndefinedFunction:
        parts.append("store functions NOT INSTALLED (transcripts stay off)")
    except (psycopg.Error, ValueError, TypeError) as e:
        parts.append(f"store not readable ({type(e).__name__})")
    account = sources.bq_day
    if account is not None and CHAT in getattr(account, "kinds", ()):
        snap = account.snapshot()
        parts.append(f"chat BigQuery {gb(snap.used[CHAT])} of {gb(snap.limits[CHAT])}")
    else:
        parts.append("chat BigQuery not configured (no fills)")
    return "chat transcripts: on, " + ", ".join(parts), True


def chat_check_failed(settings: Settings) -> bool:
    """`--check` fails when HUB_CHAT is on and its prompt cannot be used (the worker itself would
    start with chat disabled; a pre-deploy check must catch it)."""
    return settings.chat is not None and settings.chat.on and settings.chat.prompt_problem is not None


def poll_dry_run(
    env: Mapping[str, str] | None,
    now: datetime | None = None,
    out: Callable[[str], None] = print,
    source: Any | None = None,
) -> int:
    """`--poll-dry-run`: what one detect poll and the nightly sweep WOULD scan, from BigQuery dry
    runs (nothing is read or billed, nothing counts against the day account), and what the
    polls of a working day would add up to. Uses its own per-process runner (`source`: tests
    pass one on a fake client). Needs only the BigQuery and working-hours settings."""
    from hub_worker.scheduler import POLLER_EVERY_S, WorkWindow
    from hub_worker.sources.settings import load_bigquery_settings
    from hub_worker.sync.settings import load_poller_settings

    try:
        settings = load_settings(env)
        poller = load_poller_settings(env)
        bq = load_bigquery_settings(env)
        source = source if source is not None else build_transcript_source(env)
    except ConfigError as e:
        return _refuse(str(e), EXIT_CONFIG)
    now = now or datetime.now(UTC)
    window = WorkWindow(settings.work_start, settings.work_stop)
    seconds = (window.stop.hour * 3600 + window.stop.minute * 60) - (
        window.start.hour * 3600 + window.start.minute * 60
    )
    polls = int(seconds // POLLER_EVERY_S)
    try:
        poll = source.detect_dry_run(call_window_start=now - poller.window, processed_after=None)
        sweep = source.detect_dry_run(call_window_start=now - poller.sweep_window, processed_after=None)
    except Exception as e:
        out(f"poll dry run FAILED: {e}")
        return 1
    day = poll * polls
    hours = poller.window.total_seconds() / 3600
    start, stop = window.start.strftime("%H:%M"), window.stop.strftime("%H:%M")
    out(
        f"poll dry run: one detect poll ({hours:.0f} hours of partitions) would scan {poll:,} bytes "
        f"({poll / 1e9:.3f} GB); per-query cap {bq.max_bytes_billed:,}"
    )
    out(
        f"poll dry run: the nightly sweep ({poller.sweep_window.days} days) would scan {sweep:,} bytes "
        f"({sweep / 1e9:.3f} GB)"
    )
    out(
        f"poll dry run: {polls} polls a day ({start} to {stop} IST, every {POLLER_EVERY_S / 60:.0f} "
        f"minutes) would scan {day:,} bytes ({day / 1e9:.3f} GB); the transcript day allowance is "
        f"{bq.max_bytes_day:,} (HUB_BQ_TRANSCRIPT_DAY_MAX_BYTES), which also covers the job runner's "
        "text fetches, the sweep and the audit"
    )
    return 0


def _refuse(message: str, code: int) -> int:
    print(f"hub-worker: refusing to start: {message}", file=sys.stderr)
    return code


def _backfill_window(months: int, activity_days: int) -> tuple[datetime, datetime, datetime]:
    from hub_worker.sources.bigquery_facts import months_back

    now = datetime.now(UTC)
    start_day = months_back(now.date(), months)
    start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=UTC)
    return start, now, now - timedelta(days=activity_days)


def backfill_facts(
    args: argparse.Namespace,
    settings: Settings,
    db: DbSettings,
    sources: Sources,
    env: Mapping[str, str] | None,
) -> int:
    """`--backfill-facts`: design 4.4 steps 1 to 4 through the facts sync (see sync.backfill)."""
    from hub_worker.sources.settings import load_facts_query_settings
    from hub_worker.sync.backfill import plan_batches, run_backfill
    from hub_worker.sync.settings import load_facts_settings

    source = sources.facts
    if source is None:
        return _refuse("the facts source is not configured (no sources.json in HUB_PRIVATE_DIR)", EXIT_CONFIG)
    if not 1 <= args.months <= 36 or not 1 <= args.batch_days <= 366:
        return _refuse("--months must be 1 to 36 and --batch-days 1 to 366", EXIT_CONFIG)
    try:
        limits = load_facts_query_settings(env)
        facts_settings = load_facts_settings(env)
    except ConfigError as e:
        return _refuse(str(e), EXIT_CONFIG)
    start, end, activity_from = _backfill_window(args.months, limits.activity_backfill_days)
    use_process_cap(source, limits.max_bytes_total)

    if args.dry_run:
        return _backfill_dry_run(source, plan_batches(start, end, args.batch_days), activity_from)

    lock = SingleInstanceLock(db.session_url, application_name="hub-worker-backfill")
    try:
        if not lock.acquire():
            print(
                "hub-worker: another worker process holds the lock; stop it before the backfill",
                file=sys.stderr,
            )
            return EXIT_BUSY
    except psycopg.Error as e:
        return _refuse(f"the database cannot be reached for the lock ({type(e).__name__})", EXIT_UNREACHABLE)
    try:
        result = run_backfill(
            lambda: connect_from(db),
            source,
            StatusMap.load(settings.private_dir),
            facts_settings,
            window_start=start,
            window_end=end,
            batch_days=args.batch_days,
            activity_from=activity_from,
            restart=args.restart,
            timeouts=Timeouts.from_settings(db, facts=True),
        )
    except psycopg.OperationalError as e:
        return _refuse(f"the database cannot be reached ({type(e).__name__})", EXIT_UNREACHABLE)
    finally:
        lock.release()
    return 0 if result.ok else 1


def _backfill_dry_run(source: Any, batches: list[tuple[datetime, datetime]], activity_from: datetime) -> int:
    """Bytes each query of the backfill would scan, from dry runs; nothing runs."""
    planned = getattr(source, "planned_queries", None)
    runner = getattr(source, "runner", None)
    if not callable(planned) or runner is None:
        return _refuse("this facts source cannot report a dry run", EXIT_CONFIG)
    per: dict[str, int] = {}
    for name, sql, params in planned():
        try:
            per[name] = runner.dry_run(name, sql, params)
        except Exception as e:
            print(f"facts backfill dry run: {name} FAILED: {e}")
            return 1
        print(f"facts backfill dry run: {name}: {per[name]:,} bytes")
    activity_batches = sum(1 for _, end in batches if end > activity_from)
    activity = sum(v for k, v in per.items() if k.startswith("activity_"))
    total = per.get("people", 0) + per.get("leads", 0) + len(batches) * per.get("calls_backfill_batch", 0)
    total += activity_batches * activity
    print(
        f"facts backfill dry run: {len(batches)} batches; estimated scan {total:,} bytes "
        f"({total / 1e9:.2f} GB) against the process cap of {runner.max_bytes_total:,}"
    )
    return 0


def load_dials(
    args: argparse.Namespace,
    settings: Settings,
    db: DbSettings,
    sources: Sources,
    env: Mapping[str, str] | None,
) -> int:
    """`--load-dials`: the first load of the dials (see sync.dials_load)."""
    from hub_worker.sources.settings import load_facts_query_settings
    from hub_worker.sync.dials_load import CHUNK_MAX, CHUNK_MIN, run_dials_load
    from hub_worker.sync.settings import load_facts_settings

    source = sources.facts
    if source is None:
        return _refuse("the facts source is not configured (no sources.json in HUB_PRIVATE_DIR)", EXIT_CONFIG)
    if not CHUNK_MIN <= args.chunk_leads <= CHUNK_MAX:
        return _refuse(f"--chunk-leads must be {CHUNK_MIN} to {CHUNK_MAX}", EXIT_CONFIG)
    try:
        limits = load_facts_query_settings(env)
        facts_settings = load_facts_settings(env)
    except ConfigError as e:
        return _refuse(str(e), EXIT_CONFIG)
    if not getattr(source, "dials", False):
        return _refuse(
            "the dials load needs HUB_FACTS_DIALS=on (and HUB_FACTS_CALLS_KEEP=talked)", EXIT_CONFIG
        )
    use_process_cap(source, limits.max_bytes_total)

    if args.dry_run:
        return _dials_load_dry_run(source, db, args.chunk_leads)

    lock = SingleInstanceLock(db.session_url, application_name="hub-worker-load-dials")
    try:
        if not lock.acquire():
            print(
                "hub-worker: another worker process holds the lock; stop it before the dials load",
                file=sys.stderr,
            )
            return EXIT_BUSY
    except psycopg.Error as e:
        return _refuse(f"the database cannot be reached for the lock ({type(e).__name__})", EXIT_UNREACHABLE)
    try:
        result = run_dials_load(
            lambda: connect_from(db),
            source,
            facts_settings,
            chunk_leads=args.chunk_leads,
            restart=args.restart,
            timeouts=Timeouts.from_settings(db, facts=True),
        )
    except psycopg.OperationalError as e:
        return _refuse(f"the database cannot be reached ({type(e).__name__})", EXIT_UNREACHABLE)
    finally:
        lock.release()
    return 0 if result.ok else 1


def _dials_load_dry_run(source: Any, db: DbSettings, chunk_leads: int) -> int:
    """The bytes one chunk's query would scan (a BigQuery dry run: nothing read or billed) and the
    estimate for every chunk. Reads only the number of leads from the database; writes nothing."""
    from hub_worker.sync.dials_load import lead_ids_to_load

    planned = {name: (sql, params) for name, sql, params in getattr(source, "planned_queries", lambda: [])()}
    runner = getattr(source, "runner", None)
    if "dials_load" not in planned or runner is None:
        return _refuse("this facts source cannot report a dry run of the dials load", EXIT_CONFIG)
    try:
        with connect_from(db) as conn, transaction(conn):
            leads = len(lead_ids_to_load(conn))
    except psycopg.Error as e:
        return _refuse(f"the database cannot be reached ({type(e).__name__})", EXIT_UNREACHABLE)
    sql, params = planned["dials_load"]
    try:
        one = runner.dry_run("dials_load", sql, params)
    except Exception as e:
        print(f"dials load dry run: FAILED: {e}")
        return 1
    chunks = -(-leads // chunk_leads)
    total = one * chunks
    print(f"dials load dry run: one chunk's query would scan {one:,} bytes ({one / 1e9:.2f} GB)")
    print(
        f"dials load dry run: {leads} leads in {chunks} chunks of up to {chunk_leads}; estimated scan "
        f"{total:,} bytes ({total / 1e9:.2f} GB) against the process cap of {runner.max_bytes_total:,}"
    )
    return 0


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    clock: Callable[[], float] = time.time,
    spacy_loader: Callable[[str], tuple[Any, str]] = load_spacy,
    sources_factory: SourcesFactory = default_sources,
) -> int:
    args = _parser().parse_args(argv)
    if args.poll_dry_run:
        return poll_dry_run(env)
    try:
        settings = load_settings(env)
        startup_check(settings, spacy_loader=spacy_loader)
        db = load_db_settings(env)
        if not args.check:
            # the retention and restore settings stop the start when wrong (HUB_RETENTION_ANALYSED_MODE=on
            # needs HUB_RETENTION_MODE=on and HUB_ARCHIVE_MODE=on); `--check` reports them instead
            from hub_worker.retention.settings import load_restore_settings, load_retention_settings

            load_retention_settings(env)
            load_restore_settings(env)
        captions = load_caption_settings(env)  # a wrong HUB_CAPTIONS_* stops the start
        sources = sources_factory(settings, env)
    except (ConfigError, PrivateContentError) as e:
        return _refuse(str(e), EXIT_CONFIG)
    configure_logging(settings.log_level, settings.log_salt)

    if args.archive_init:
        return archive_init(settings, env)
    if args.restore_lead is not None:
        return restore_lead(args.restore_lead, db, sources)
    if args.restore_drop is not None:
        return restore_drop(args.restore_drop, db)

    if args.check:
        try:
            check_database(db)
        except psycopg.Error as e:
            return _refuse(
                f"the database cannot be reached as the worker ({type(e).__name__})", EXIT_UNREACHABLE
            )
        log.info("settings, private content and the database are fine")
        print(describe_sources(sources))
        print(describe_facts_schedule(settings))
        if sources.facts is not None:
            print(describe_dials(env, db))
            print(describe_pod_mapping(sources, db))
        print(describe_retention(env))
        print(describe_archive(settings, env, db))
        print(describe_restore(env, sources))
        line, readable = describe_bq_day(sources)
        print(line)
        print(describe_model_limit(settings, db))
        print(describe_chat(settings))
        for lead_load_line in describe_lead_load(env, sources):
            print(lead_load_line)
        print(captions.describe())
        tx_line, tx_ok = describe_chat_transcripts(settings, db, sources)
        if chat_tx_on(settings):
            print(tx_line)
        if not readable:
            return _refuse("the BigQuery day account cannot be read", EXIT_UNREACHABLE)
        if chat_check_failed(settings):
            return _refuse("HUB_CHAT is on but the chat prompt cannot be used", EXIT_CONFIG)
        if not tx_ok:
            return _refuse("HUB_CHAT_TX is on but the chat prompt v2 cannot be used", EXIT_CONFIG)
        return 0

    if args.backfill_facts:
        return backfill_facts(args, settings, db, sources, env)
    if args.load_dials:
        return load_dials(args, settings, db, sources, env)

    lock = SingleInstanceLock(db.session_url, application_name="hub-worker-lock")
    try:
        if not lock.acquire():
            log.info("another worker process holds the single-instance lock; exiting")
            return 0
    except psycopg.Error as e:
        return _refuse(f"the database cannot be reached for the lock ({type(e).__name__})", EXIT_UNREACHABLE)
    try:
        service = Service(settings, db, sources, env=env, nlp_loader=spacy_loader, clock=clock)
        closed = service.close_interrupted_runs()
        if closed:
            log.warning("closed %d runs a stopped process left open", closed)
        if sources.bq_day is not None and sources.bq_day.load():
            # the day so far, saved by an earlier process (a failed read is logged; reads then
            # stay stopped until it can be read, and /healthz warns bq_day_unsaved)
            from hub_worker.sources.bq_day import describe

            log.info("%s", describe(sources.bq_day.snapshot()))
        if service.limit_guard is not None and service.limit_guard.load():
            # a stop saved before the restart holds again at once (a failed read is logged; no
            # model call then runs until it can be read)
            snap = service.limit_guard.snapshot()
            if snap.stopped(time.time()):
                log.warning("model limit: model calls stay stopped by the weekly limit floor")
        if args.housekeeping:
            return run_housekeeping(service.record_housekeeping(service.housekeeping()))

        scheduler = Scheduler(
            service.loops(),
            WorkWindow(settings.work_start, settings.work_stop),
            clock=clock,
            drain_s=settings.drain_timeout_s,
            on_drain_timeout=service.abort,
        )
        service.lock_alive = lock.is_held
        service.on_lock_lost = scheduler.request_stop
        health = HealthServer(
            settings.health_host,
            settings.health_port,
            scheduler.heartbeats,
            clock=clock,
            max_age_s=settings.heartbeat_stale_s,
            reading=lambda: service.monitor,
            limits=service.monitor_limits,
            bq_day=sources.bq_day.snapshot if sources.bq_day is not None else None,
            model_limit=service.model_limit_snapshot,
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
            service.runner.close()  # no transcript text outlives the run
    except psycopg.OperationalError as e:
        return _refuse(f"the database cannot be reached ({type(e).__name__})", EXIT_UNREACHABLE)
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
