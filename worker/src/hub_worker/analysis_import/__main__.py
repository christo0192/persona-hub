"""`python -m hub_worker.analysis_import`: load the earlier, approved analysis and its reference content.

    python -m hub_worker.analysis_import reference --dry-run      diff of personas and labels, writes nothing
    python -m hub_worker.analysis_import reference                write them (administrator connection)
    python -m hub_worker.analysis_import leads --dry-run          reconcile, map and count; writes nothing
    python -m hub_worker.analysis_import leads [--limit N]        write the per-lead results (worker role)
    python -m hub_worker.analysis_import pull-leads --dry-run     count the skipped leads to look up and
                                                                  the bytes the queries would scan
    python -m hub_worker.analysis_import pull-leads               look them up in one facts run

Settings: HUB_PRIVATE_DIR (holds analysis_import.json, see `config`; `--config` names another
file), HUB_DATABASE_URL (the worker's connection, for `leads` and `pull-leads`), HUB_ADMIN_DATABASE_URL
or `--admin-url` (an administrator connection, for `reference` only). A `leads --dry-run` without
HUB_DATABASE_URL checks the files only; with it, it also counts the leads it would skip.
`pull-leads` also needs the facts source (`sources.json` and the BigQuery settings of the worker).

Order: `reference` first (persona statistics need the personas), then `leads`; optionally
`pull-leads` (see `pull`) and `leads` again. Before anything is written, `leads` counts the
input's totals and compares them with the expected totals file; any difference stops it, naming
the measure. After writing it counts again from the database, and on a full run writes
`persona_stat` for the as-of day with the approved figures of the input (see `writer`).

Everything printed is a count, a code or a measure name: never a lead id, a name or a text.
Exit codes: 0 done, 1 the reconciliation found a difference (or a dry run was refused), 2 a
setting, the configuration or an input file is missing or wrong, 3 the database cannot be reached,
a batch failed (rolled back; run again to resume) or the pull's facts run failed (rolled back),
4 `pull-leads` found another worker process holding the single-instance lock and ran nothing.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import psycopg

from hub_worker.analysis_import import pull, reconcile, reference, writer
from hub_worker.analysis_import.config import (
    CONFIG_FILE,
    ImportConfig,
    ImportConfigError,
    load_config,
    load_expected,
)
from hub_worker.analysis_import.inputs import InputError, read_analysis
from hub_worker.analysis_import.mapping import LeadRows, Mapper
from hub_worker.config import DEFAULT_PRIVATE_DIR, ConfigError, load_settings
from hub_worker.db import SingleInstanceLock, Timeouts, connect_from, load_db_settings
from hub_worker.db.bookkeeping import describe_exception
from hub_worker.db.connection import connect, transaction
from hub_worker.persona import PERSONA_CODE_RE
from hub_worker.private_content import PrivateContentError
from hub_worker.status_map import StatusMap
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.settings import load_facts_settings

Out = Callable[[str], None]
SourceFactory = Callable[[Mapping[str, str]], Any]
EXIT_BUSY = 4  # pull-leads: another worker process holds the single-instance lock


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hub_worker.analysis_import", description="Load the earlier approved analysis"
    )
    p.add_argument(
        "--config", type=Path, default=None, help=f"configuration file (default <private>/{CONFIG_FILE})"
    )
    sub = p.add_subparsers(dest="part", required=True)
    r = sub.add_parser("reference", help="persona definitions and taxonomy labels (administrator connection)")
    r.add_argument("--dry-run", action="store_true", help="show added / changed / unchanged, write nothing")
    r.add_argument(
        "--admin-url", default=None, help="administrator connection string (else HUB_ADMIN_DATABASE_URL)"
    )
    leads = sub.add_parser("leads", help="per-lead results (worker connection, HUB_DATABASE_URL)")
    leads.add_argument("--dry-run", action="store_true", help="reconcile, map and count; write nothing")
    leads.add_argument(
        "--limit", type=int, default=None, help="only the first N leads (by lead id), for trials"
    )
    leads.add_argument("--batch-size", type=int, default=200, help="leads per transaction (default 200)")
    pulling = sub.add_parser(
        "pull-leads", help="look up the input's skipped leads in one facts run (worker connection)"
    )
    pulling.add_argument(
        "--dry-run", action="store_true", help="count the leads and the bytes it would scan; run nothing"
    )
    return p


def _config_path(arg: Path | None, env: Mapping[str, str]) -> Path:
    if arg is not None:
        return arg.expanduser().resolve()
    raw = (env.get("HUB_PRIVATE_DIR") or "").strip()
    base = Path(raw).expanduser().resolve() if raw else DEFAULT_PRIVATE_DIR
    return base / CONFIG_FILE


def _connect(url: str) -> psycopg.Connection:
    return connect(url, application_name="hub-analysis-import")


def _reference(cfg: ImportConfig, args: argparse.Namespace, env: Mapping[str, str], out: Out) -> int:
    ref = reference.read_reference(cfg.persona_definitions, cfg.persona_extras, cfg.taxonomy)
    out(f"reference content: {len(ref.personas)} personas, {len(ref.labels)} taxonomy labels in the files")
    url = args.admin_url or (env.get("HUB_ADMIN_DATABASE_URL") or "").strip()
    if not url:
        out("reference: an administrator connection is needed (--admin-url or HUB_ADMIN_DATABASE_URL)")
        return 2
    try:
        with _connect(url) as conn:
            if args.dry_run:
                personas, labels = reference.diff_reference(conn, ref)
            else:
                personas, labels = reference.apply_reference(conn, ref)
    except psycopg.Error as e:
        out(f"reference: the database refused or could not be reached ({type(e).__name__})")
        return 3
    verb = "would write" if args.dry_run else "written"
    out(f"{personas.line('app.persona')} ({verb})")
    out(f"{labels.line('app.taxonomy_label')} ({verb})")
    return 0


def _drops(mapper: Mapper, out: Out) -> None:
    if not mapper.drops.counts:
        out("dropped: none")
        return
    out("dropped or left out, by reason:")
    for reason, n in sorted(mapper.drops.counts.items()):
        out(f"  {reason:<34} {n:>8}")


def _leads(cfg: ImportConfig, args: argparse.Namespace, env: Mapping[str, str], out: Out) -> int:
    if args.limit is not None and args.limit < 1:
        out("leads: --limit must be 1 or more")
        return 2
    if not 1 <= args.batch_size <= 5000:
        out("leads: --batch-size must be from 1 to 5000")
        return 2
    expected = load_expected(cfg.expected)
    data = read_analysis(cfg.app_data, cfg.lead_profiles)
    mapper = Mapper(cfg, data.persona_labels)
    placed = {lead.lead_id: mapper.placed(lead) for lead in data.leads}

    # ---- reconciliation before writing: input files against the approved figures
    lines = reconcile.compare(reconcile.expected_measures(expected), reconcile.measures(placed.values()))
    out(f"input: {len(data.leads)} leads in the app data; {sum(1 for x in data.leads if x.profile is None)}"
        f" without a profile; {data.profiles_without_lead} profiles without a lead")  # fmt: skip
    out("reconciliation of the input files with the expected totals:")
    for line in reconcile.table(lines):
        out(line)
    bad = reconcile.differences(lines)
    if bad:
        out(
            "RECONCILIATION FAILED, nothing written. Measures that differ: "
            + ", ".join(x.measure for x in bad)
        )
        return 1

    chosen = data.leads[: args.limit] if args.limit is not None else data.leads
    rows: list[LeadRows] = [r for r in (mapper.map_lead(lead) for lead in chosen) if r is not None]
    n_items, n_ex = sum(len(r.items) for r in rows), sum(len(r.exchanges) for r in rows)
    out(
        f"mapped: {len(rows)} of {len(chosen)} leads; {n_items} items, {n_ex} objection exchanges,"
        f" {len(rows)} persona rows, {len(rows)} cards"
    )
    _drops(mapper, out)

    url = (env.get("HUB_DATABASE_URL") or "").strip()
    if args.dry_run and not url:
        out("dry run: files only (HUB_DATABASE_URL not set); nothing written")
        return 0
    if not url:
        out("leads: HUB_DATABASE_URL must be set")
        return 2
    try:
        with _connect(url) as conn:
            return _write(conn, cfg, args, rows, placed, out)
    except psycopg.OperationalError as e:
        out(f"leads: the database cannot be reached ({type(e).__name__})")
        return 3


def _write(
    conn: psycopg.Connection,
    cfg: ImportConfig,
    args: argparse.Namespace,
    rows: Sequence[LeadRows],
    placed: Mapping[str, reconcile.Placed],
    out: Out,
) -> int:
    stamp = cfg.stamp
    have = writer.personas_in_database(conn)
    needed = {r.persona.persona_code for r in rows if PERSONA_CODE_RE.fullmatch(r.persona.persona_code)}
    needed |= {r.persona.persona_suggested for r in rows if r.persona.persona_suggested}
    missing = sorted(needed - have)
    if args.dry_run:
        skips: dict[str, int] = {}
        ids = [r.lead_id for r in rows]
        for i in range(0, len(ids), 1000):
            with transaction(conn):
                for reason in writer.classify(conn, ids[i : i + 1000], stamp).values():
                    skips[reason] = skips.get(reason, 0) + 1
        out(f"dry run: {len(rows) - sum(skips.values())} leads would be written; skipped by reason: "
            + (", ".join(f"{k} {v}" for k, v in sorted(skips.items())) or "none"))  # fmt: skip
        if missing:
            out(
                f"dry run: personas not yet in the database: {', '.join(missing)}"
                " (load the reference content first)"
            )
        out("dry run: nothing written")
        return 0
    if missing:
        out(
            f"leads: personas not in the database: {', '.join(missing)};"
            " run `reference` first. Nothing written."
        )
        return 2

    def progress(n: int, rep: writer.WriteReport) -> None:
        if n % 10 == 0:
            out(f"  batch {n}: {rep.leads_written} leads written so far")

    try:
        rep = writer.write_all(conn, rows, stamp, batch_size=args.batch_size, progress=progress)
    except writer.BatchFailed as e:
        out(f"leads: {e}")
        return 3
    out(f"written: {rep.leads_written} leads in {rep.batches} batches; skipped by reason: "
        + (", ".join(f"{k} {v}" for k, v in sorted(rep.skipped.items())) or "none"))  # fmt: skip
    for table in ("lead_persona", "lead_insight", "lead_item", "objection_exchange"):
        out(f"  {table:<20} {rep.rows[table]:>8} inserted or changed, {rep.unchanged[table]:>8} unchanged,"
            f" {rep.deleted[table]:>6} of the import's own removed")  # fmt: skip
    missing = rep.calls_not_stored
    out(f"rows naming a call that is not stored (written; shown without a call number): "
        f"{missing['lead_item']} items, {missing['objection_exchange']} exchanges")  # fmt: skip

    # ---- reconciliation after writing: the database against what this run meant to write
    intended = reconcile.measures(placed[i] for i in rep.loaded_ids)
    found = reconcile.measures(writer.loaded_placements(conn, stamp, rep.loaded_ids))
    lines = reconcile.compare(intended, found)
    out("re-count from the database of the leads this run wrote, against the input:")
    for line in reconcile.table(lines):
        out(line)
    bad = reconcile.differences(lines)
    if bad:
        out("RECONCILIATION AFTER WRITING FAILED. Measures that differ: " + ", ".join(x.measure for x in bad))
        return 1
    expected = reconcile.expected_measures(load_expected(cfg.expected))
    total = reconcile.compare(expected, reconcile.measures(writer.loaded_placements(conn, stamp)))
    differ = reconcile.differences(total)
    if differ:
        verdict = (
            f"{len(differ)} measures differ (" + ", ".join(x.measure for x in differ) + ");"
            " expected when leads were skipped or --limit was given"
        )
    else:
        verdict = "every measure matches"
    out(f"all of the import's rows in the database against the expected totals: {verdict}")
    if args.limit is None:
        stat_lines = writer.write_persona_stats(conn, stamp, placed)
        n = sum(1 for x in stat_lines if x.written)
        out(f"persona_stat: {n} rows written or changed for {stamp.as_of.isoformat()},"
            " with the approved figures of the input")  # fmt: skip
        _stat_table(stat_lines, out)
    else:
        out("persona_stat: not written on a --limit run")
    return 0


def _stat_table(lines: Sequence[writer.StatLine], out: Out) -> None:
    """Per persona: the approved figures, how many of those leads are in the lead list now, and
    the difference (counts and codes only)."""
    out(f"  {'persona':<8} {'leads':>7} {'loaded':>7} {'missing':>7}"
        f" {'prov':>6} {'loaded':>7} {'missing':>7}  row")  # fmt: skip
    for x in lines:
        s = x.stats
        out(f"  {x.pid:<8} {s['leads']:>7} {s['loaded']:>7} {s['leads'] - s['loaded']:>7}"
            f" {s['provisional']:>6} {s['provisional_loaded']:>7}"
            f" {s['provisional'] - s['provisional_loaded']:>7}  {x.state}")  # fmt: skip


def _real_facts_source(env: Mapping[str, str]) -> Any | None:
    """The worker's own facts source (BigQuery, from `sources.json` in the private directory), its
    bytes counted per process against `HUB_BQ_TOTAL_MAX_BYTES` like every one-shot command."""
    from hub_worker.__main__ import build_facts_source, use_process_cap
    from hub_worker.sources.settings import load_facts_query_settings

    source = build_facts_source(load_settings(env), env)
    if source is not None:
        use_process_cap(source, load_facts_query_settings(env).max_bytes_total)
    return source


def _pull(
    cfg: ImportConfig, args: argparse.Namespace, env: Mapping[str, str], out: Out, facts_source: SourceFactory
) -> int:
    data = read_analysis(cfg.app_data, cfg.lead_profiles)
    input_ids = [lead.lead_id for lead in data.leads]
    try:
        db = load_db_settings(env)
        settings = load_settings(env)
        facts_settings = load_facts_settings(env)
        status_map = StatusMap.load(settings.private_dir)
    except (ConfigError, PrivateContentError) as e:
        out(f"pull-leads: {e}")
        return 2
    try:
        with connect_from(db) as conn:
            todo = pull.plan(conn, input_ids, india_list_complete=not facts_settings.retention.on)
    except psycopg.OperationalError as e:
        out(f"pull-leads: the database cannot be reached ({type(e).__name__})")
        return 3
    for line in todo.lines("pull-leads"):
        out(line)
    try:
        source = facts_source(env)
    except (ConfigError, PrivateContentError) as e:
        out(f"pull-leads: {e}")
        return 2
    if source is None:
        out("pull-leads: the facts source is not configured (no sources.json in HUB_PRIVATE_DIR)")
        return 2
    if args.dry_run:
        out(f"pull-leads dry run: {len(todo.to_look_up)} leads would be looked up")
        return pull.dry_run(source, len(todo.to_look_up), out)
    if not todo.to_look_up:
        out("pull-leads: nothing to look up; nothing run")
        return 0

    lock = SingleInstanceLock(db.session_url, application_name="hub-analysis-import-pull")
    try:
        if not lock.acquire():
            out("pull-leads: another worker process holds the single-instance lock; stop it first")
            return EXIT_BUSY
    except psycopg.Error as e:
        out(f"pull-leads: the database cannot be reached for the lock ({type(e).__name__})")
        return 3
    try:
        with connect_from(db) as conn:
            report = run_facts_sync(
                conn,
                source,
                status_map,
                facts_settings,
                timeouts=Timeouts.from_settings(db, facts=True),
                pull_ids=todo.to_look_up,
            )
            now_stored = pull.stored_now(conn, todo.to_look_up)
    except Exception as e:  # the run rolled back as a whole and is logged as failed in sync_run
        out(f"pull-leads: the facts run failed and was rolled back: {describe_exception(e)}")
        return 3
    finally:
        lock.release()
    for line in pull.report_lines(report.run_id, report.counts, len(todo.to_look_up), now_stored):
        out(line)
    return 0


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    out: Out = print,
    *,
    facts_source: SourceFactory = _real_facts_source,
) -> int:
    args = _parser().parse_args(argv)
    env = os.environ if env is None else env
    try:
        cfg = load_config(_config_path(args.config, env))
        if args.part == "reference":
            return _reference(cfg, args, env, out)
        if args.part == "pull-leads":
            return _pull(cfg, args, env, out, facts_source)
        return _leads(cfg, args, env, out)
    except (ImportConfigError, InputError, reference.ReferenceError) as e:
        out(f"analysis import: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
