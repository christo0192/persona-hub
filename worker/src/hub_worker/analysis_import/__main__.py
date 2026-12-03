"""`python -m hub_worker.analysis_import`: load the earlier, approved analysis and its reference content.

    python -m hub_worker.analysis_import reference --dry-run      diff of personas and labels, writes nothing
    python -m hub_worker.analysis_import reference                write them (administrator connection)
    python -m hub_worker.analysis_import leads --dry-run          reconcile, map and count; writes nothing
    python -m hub_worker.analysis_import leads [--limit N]        write the per-lead results (worker role)

Settings: HUB_PRIVATE_DIR (holds analysis_import.json, see `config`; `--config` names another
file), HUB_DATABASE_URL (the worker's connection, for `leads`), HUB_ADMIN_DATABASE_URL or
`--admin-url` (an administrator connection, for `reference` only). A `leads --dry-run` without
HUB_DATABASE_URL checks the files only; with it, it also counts the leads it would skip.

Order: `reference` first (persona statistics need the personas), then `leads`. Before anything is
written, `leads` counts the input's totals and compares them with the expected totals file; any
difference stops it, naming the measure. After writing it counts again from the database.

Everything printed is a count, a code or a measure name: never a lead id, a name or a text.
Exit codes: 0 done, 1 the reconciliation found a difference, 2 a setting, the configuration or an
input file is missing or wrong, 3 the database cannot be reached or a batch failed (rolled back;
run again to resume).
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import psycopg

from hub_worker.analysis_import import reconcile, reference, writer
from hub_worker.analysis_import.config import (
    CONFIG_FILE,
    ImportConfig,
    ImportConfigError,
    load_config,
    load_expected,
)
from hub_worker.analysis_import.inputs import InputError, read_analysis
from hub_worker.analysis_import.mapping import LeadRows, Mapper
from hub_worker.config import DEFAULT_PRIVATE_DIR
from hub_worker.db.connection import connect, transaction
from hub_worker.persona import PERSONA_CODE_RE

Out = Callable[[str], None]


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
        n = writer.write_persona_stats(conn, stamp)
        out(f"persona_stat: {n} rows written or changed for {stamp.as_of.isoformat()}")
    else:
        out("persona_stat: not written on a --limit run")
    return 0


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None, out: Out = print) -> int:
    args = _parser().parse_args(argv)
    env = os.environ if env is None else env
    try:
        cfg = load_config(_config_path(args.config, env))
        if args.part == "reference":
            return _reference(cfg, args, env, out)
        return _leads(cfg, args, env, out)
    except (ImportConfigError, InputError, reference.ReferenceError) as e:
        out(f"analysis import: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
