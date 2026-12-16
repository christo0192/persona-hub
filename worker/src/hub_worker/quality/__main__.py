"""`python -m hub_worker.quality`: the pre-launch quality gate (design 7.8).

    sample          --run NAME [--seed S] [--persona-quota 20] [--arm-b-quota 10]
                    [--groups PROV,NCP,LOG,NMP] [--group-total 50] [--personas <codes>]
                    [--gold FILE] [--batch-calls 60] [--baseline-method M] [--replace]
    run             --run NAME --arm A|B|batch [--limit N] [--max-calls N] [--any-time]
    report          --run NAME     the report, and the hand-check sheets that do not exist yet
    score-sheets    --run NAME     read the filled sheets back and add them to the report
    masking-sample  --run NAME [--calls 200] [--seed S]

Everything goes to the run folder `<HUB_PRIVATE_DIR>/gate/<NAME>/` (see `quality.folder`), which
is private and stays on this machine. The database is read as the worker role
(HUB_DATABASE_URL) and never written. `run` and `masking-sample` read transcripts through the
transcript source (HUB_BQ_*); only `run` calls the model, with the arm's effort
(HUB_GATE_EFFORT_A, HUB_GATE_EFFORT_B), only inside the night window (HUB_GATE_WINDOW) unless
`--any-time` is given. Printed lines hold counts and codes only. The weekly limit floor
(HUB_MODEL_WEEKLY_MIN_LEFT_PCT, model_limit) holds here as in the worker: a reading before the
model is called, and a stop the worker saved in sync_state is obeyed (read only; this command
saves nothing); a held run stops like a usage limit.

Exit codes: 0 done (also a clean stop: window, limits, a usage limit), 2 a setting, a file of the
run folder or a filled sheet is missing or wrong, 3 the database cannot be reached.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from hub_worker.analysis.pipeline import Deps
from hub_worker.captions.reader import CaptionReader, DbPeople, staff_file
from hub_worker.captions.settings import load_caption_settings
from hub_worker.config import ConfigError, Settings, load_settings
from hub_worker.db import connect_from, load_db_settings, transaction
from hub_worker.db.settings import DbSettings
from hub_worker.logs import configure_logging
from hub_worker.masking import Masker, MaskWords, load_spacy
from hub_worker.model_limit import LimitGuard, SyncStateGuardStore
from hub_worker.model_runner import CodexRunner
from hub_worker.private_content import PrivateContentError
from hub_worker.quality.baseline import default_method, read_candidates, snapshot
from hub_worker.quality.folder import SAMPLE_FORMAT, FolderError, RunFolder, write_json
from hub_worker.quality.masking_audit import MaskingSampleExists, masking_sample
from hub_worker.quality.report import write_report
from hub_worker.quality.run import RunLimits, run_arm
from hub_worker.quality.sample import DEFAULT_GROUPS, Candidate, SampleSpec, pick_sample
from hub_worker.quality.settings import GateSettings, load_gate_settings
from hub_worker.quality.shadow import RecordingMasker
from hub_worker.quality.sheets import SheetError, score_sheets, write_sheets
from hub_worker.sources.transcripts import TranscriptSource
from hub_worker.sync.settings import load_poller_settings

Out = Callable[[str], None]
SourceFactory = Callable[[Mapping[str, str]], TranscriptSource]
RunnerFactory = Callable[[Settings], Any]
EXIT_CONFIG = 2
EXIT_UNREACHABLE = 3


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hub_worker.quality", description="Pre-launch quality gate (design 7.8)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("sample", help="pick arms A, B and the batch run from the baseline")
    s.add_argument("--run", required=True)
    s.add_argument("--seed", default=None, help="hash seed (default: the run name)")
    s.add_argument("--persona-quota", type=int, default=20)
    s.add_argument("--arm-b-quota", type=int, default=10)
    s.add_argument("--groups", default=",".join(DEFAULT_GROUPS), help="group codes, comma-separated")
    s.add_argument("--group-total", type=int, default=50)
    s.add_argument("--personas", default="", help="persona codes (default: every persona in the baseline)")
    s.add_argument("--gold", type=Path, default=None, help="file of gold-set lead ids, one per line")
    s.add_argument("--batch-calls", type=int, default=60)
    s.add_argument("--baseline-method", default=None, help="the baseline's method stamp")
    s.add_argument("--replace", action="store_true", help="replace an existing sample of this run")

    r = sub.add_parser("run", help="read one arm's leads call by call (calls the model)")
    r.add_argument("--run", required=True)
    r.add_argument("--arm", required=True, choices=("A", "B", "batch"))
    r.add_argument("--limit", type=int, default=None, help="at most this many leads in this run")
    r.add_argument("--max-calls", type=int, default=None, help="at most about this many calls in this run")
    r.add_argument("--any-time", action="store_true", help="ignore the night window")

    rep = sub.add_parser("report", help="compare and write the report and the hand-check sheets")
    rep.add_argument("--run", required=True)
    sc = sub.add_parser("score-sheets", help="score the filled hand-check sheets into the report")
    sc.add_argument("--run", required=True)

    m = sub.add_parser("masking-sample", help="masked calls for a person to mark names left")
    m.add_argument("--run", required=True)
    m.add_argument("--calls", type=int, default=200)
    m.add_argument("--seed", default=None, help="hash seed (default: the sample's seed, else the run name)")
    m.add_argument("--baseline-method", default=None)
    return p


def default_source(env: Mapping[str, str]) -> TranscriptSource:
    from hub_worker.sources.bigquery import BigQueryTranscriptSource
    from hub_worker.sources.settings import load_bigquery_settings

    return BigQueryTranscriptSource(
        load_bigquery_settings(env), captions_mode=load_caption_settings(env).mode
    )


def caption_source(source: Any, env: Mapping[str, str], settings: Settings) -> Any:
    """The transcript source as the quality tools read it: through the caption reader, so a
    caption text is converted and scrubbed before anything here sees it (hub_worker.captions)."""
    db = load_db_settings(env)
    keep = MaskWords.load(settings.private_dir).keep
    people = DbPeople(lambda: connect_from(db), lambda: keep, staff_file(settings.private_dir))
    return CaptionReader(source, load_caption_settings(env), people, lambda: keep)


def build_masker(
    conn: psycopg.Connection, settings: Settings, nlp_loader: Callable[[str], tuple[Any, str]]
) -> Masker:
    """The production masker: the masking words, the advisor roster from the database and the
    name model. Refuses when name detection is required and not available."""
    nlp, note = nlp_loader(settings.spacy_model) if settings.mask_require_ner else (None, "name model off")
    if settings.mask_require_ner and nlp is None:
        raise ConfigError(f"HUB_MASK_REQUIRE_NER is on but name detection is not available ({note})")
    with transaction(conn):
        names = [
            n for row in conn.execute("select name, pa_name from worker.person").fetchall() for n in row if n
        ]
    return Masker(MaskWords.load(settings.private_dir), roster_names=names, nlp=nlp, ner_note=note)


def _codes(raw: str) -> tuple[str, ...]:
    return tuple(c.strip() for c in raw.split(",") if c.strip())


def _read_gold(path: Path | None) -> set[str]:
    if path is None:
        return set()
    if not path.is_file():
        raise ConfigError("the gold-set file was not found")
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def _method(args: argparse.Namespace, settings: Settings) -> str:
    method = args.baseline_method or default_method(settings.private_dir)
    if not method:
        raise ConfigError("the baseline's method is not known: give --baseline-method")
    return method


def _sample(
    args: argparse.Namespace,
    settings: Settings,
    conn: psycopg.Connection,
    out: Out,
    clock: Callable[[], datetime],
) -> int:
    folder = RunFolder(settings.private_dir, args.run)
    if folder.sample_path.exists() and not args.replace:
        out(f"sample: run {args.run} already has a sample; give --replace to pick it again")
        return EXIT_CONFIG
    spec = SampleSpec(
        seed=args.seed or args.run,
        personas=_codes(args.personas),
        persona_quota=args.persona_quota,
        arm_b_quota=args.arm_b_quota,
        groups=_codes(args.groups),
        group_total=args.group_total,
        batch_calls=args.batch_calls,
    )
    method = _method(args, settings)
    leads = read_candidates(conn, method)
    with_calls = [b for b in leads if b.loaded_calls]
    picked = pick_sample(
        [Candidate(b.lead_id, b.code, len(b.loaded_calls)) for b in with_calls], spec, _read_gold(args.gold)
    )
    ids = {e["lead_id"] for arm in picked["arms"].values() for e in arm}
    doc = {
        "format": SAMPLE_FORMAT,
        "run": args.run,
        "created_at": clock(),
        "baseline_method": method,
        "baseline_leads": len(leads),
        "baseline_leads_without_loaded_calls": len(leads) - len(with_calls),
        **picked,
    }
    write_json(folder.baseline_path, snapshot(conn, method, [b for b in with_calls if b.lead_id in ids]))
    write_json(folder.sample_path, doc)
    out(
        f"sample: {len(with_calls)} baseline leads with loaded calls"
        f" ({doc['baseline_leads_without_loaded_calls']}"
        " without); per stratum (available / arm A / arm B, short where under the quota):"
    )
    for st in picked["strata"]:
        short = ""
        if st.get("short_a") or st.get("short_b"):
            short = f"  SHORT: arm A by {st.get('short_a', 0)}, arm B by {st.get('short_b', 0)}"
        out(
            f"  {st['stratum']:<6} {st['available']:>6} / {st['picked_a']:>3}"
            f" / {st.get('picked_b', '-'):>3}{short}"
        )
    g = picked["groups"]
    out(
        f"  groups together: {g['picked']} of {g['wanted']}"
        + (f"  SHORT by {g['short']}" if g["short"] else "")
    )
    if picked["other_codes"]:
        out(f"  not sampled (other codes): {picked['other_codes']}")
    e = picked["estimate"]
    out(
        f"model runs before retries: arm A {e['model_runs_a']} ({e['calls_a']} calls),"
        f" arm B {e['model_runs_b']}"
        f" ({e['calls_b']} calls), batch run {e['model_runs_batch']} ({e['calls_batch']} calls)"
    )
    out(f"written: {folder.sample_path.name} and {folder.baseline_path.name} in the run folder")
    return 0


def _run(
    args: argparse.Namespace,
    settings: Settings,
    gate: GateSettings,
    conn: psycopg.Connection,
    env: Mapping[str, str],
    out: Out,
    sources: SourceFactory,
    runner_factory: RunnerFactory,
    nlp_loader: Callable[[str], tuple[Any, str]],
    clock: Callable[[], datetime],
) -> int:
    folder = RunFolder(settings.private_dir, args.run)
    sample = folder.sample()
    effort = gate.effort_b if args.arm == "B" else gate.effort_a
    batch_size = int(sample["spec"]["batch_size"]) if args.arm == "batch" else 1
    arm_settings = replace(settings, effort=effort, batch_max_calls=max(settings.batch_max_calls, batch_size))
    masker = RecordingMasker(build_masker(conn, arm_settings, nlp_loader))
    deps = Deps.from_settings(arm_settings, masker=masker, runner=runner_factory(arm_settings))
    limits = RunLimits(args.limit, args.max_calls, None if args.any_time else gate.window)
    report = run_arm(
        folder,
        args.arm,
        conn=conn,
        source=caption_source(sources(env), env, settings),
        deps=deps,
        masker=masker,
        effort=effort,
        limits=limits,
        pause_s=gate.pause_s,
        qualify_ms=load_poller_settings(env).qualify_ms,
        clock=clock,
    )
    out(report.line())
    if report.paused_until is not None:
        out(
            "the model reported a usage limit, lock or login problem:"
            f" no run of arm {args.arm} starts before "
            f"{report.paused_until.isoformat()}"
        )
    return 0


def _report(
    args: argparse.Namespace,
    settings: Settings,
    gate: GateSettings,
    out: Out,
    clock: Callable[[], datetime],
    *,
    score: bool = False,
) -> int:
    folder = RunFolder(settings.private_dir, args.run)
    if score:
        scores = score_sheets(folder)
        out(
            "scored: "
            + (", ".join(f"{k} {v['checked']} checked" for k, v in scores.items()) or "no filled sheets")
        )
    report = write_report(folder, gate.marks, clock())
    for x in report["measures"]:
        value = "-" if x["value"] is None else f"{x['value']:.4f}"
        out(f"  {x['key']:<24} n={x['n']:<6} value={value:<8} {x['result']}")
    if not score:
        written = write_sheets(folder, gate.sheets)
        out(
            "sheets: "
            + ", ".join(f"{k} {'kept (exists)' if v < 0 else f'{v} rows'}" for k, v in written.items())
        )
    out("written: report.md and report.json in the run folder")
    return 0


def _masking(
    args: argparse.Namespace,
    settings: Settings,
    conn: psycopg.Connection,
    env: Mapping[str, str],
    out: Out,
    sources: SourceFactory,
    nlp_loader: Callable[[str], tuple[Any, str]],
) -> int:
    folder = RunFolder(settings.private_dir, args.run)
    if not 1 <= args.calls <= 5000:
        out("masking-sample: --calls must be from 1 to 5000")
        return EXIT_CONFIG
    seed = args.seed or (str(folder.sample()["spec"]["seed"]) if folder.sample_path.is_file() else args.run)
    leads = read_candidates(conn, _method(args, settings))
    masker = build_masker(conn, settings, nlp_loader)
    s = masking_sample(
        folder,
        conn,
        caption_source(sources(env), env, settings),
        masker,
        leads,
        calls=args.calls,
        seed=seed,
        min_chars=settings.min_transcript_chars,
    )
    out(
        f"masking sample: {s['written']} of {s['wanted']} calls written (masked text only); left out: "
        f"{s['left_out'] or 'none'}; name model {'on' if s['ner_applied'] else 'OFF'}"
    )
    out("next: mark names_left in masking/sheet.csv, then run score-sheets")
    return 0


def gate_runner(settings: Settings, db: DbSettings) -> CodexRunner:
    """The model runner of `run`. With the weekly limit floor on, its guard also reads the state
    the worker saved (read only), so a stop the worker found holds here too without a reading."""
    runner = CodexRunner(settings)
    if settings.model_floor_pct > 0:
        runner.use_guard(
            LimitGuard(
                settings.model_floor_pct,
                reader=runner.read_limits,
                check_s=settings.model_limit_check_s,
                check_runs=settings.model_limit_check_runs,
                store=SyncStateGuardStore(lambda: connect_from(db), read_only=True),
            )
        )
    return runner


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    out: Out = print,
    *,
    sources: SourceFactory = default_source,
    runner_factory: RunnerFactory | None = None,
    nlp_loader: Callable[[str], tuple[Any, str]] = load_spacy,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    args = _parser().parse_args(argv)
    env = os.environ if env is None else env
    try:
        settings = load_settings(env)
        configure_logging(settings.log_level, settings.log_salt)
        gate = load_gate_settings(env)
        if args.command in ("report", "score-sheets"):
            return _report(args, settings, gate, out, clock, score=args.command == "score-sheets")
        db = load_db_settings(env)
        with connect_from(db) as conn:
            if args.command == "sample":
                return _sample(args, settings, conn, out, clock)
            if args.command == "run":
                factory = runner_factory or (lambda s: gate_runner(s, db))
                return _run(args, settings, gate, conn, env, out, sources, factory, nlp_loader, clock)
            return _masking(args, settings, conn, env, out, sources, nlp_loader)
    except (ConfigError, FolderError, SheetError, PrivateContentError, MaskingSampleExists, ValueError) as e:
        out(f"quality: {e}")
        return EXIT_CONFIG
    except psycopg.OperationalError as e:
        out(f"quality: the database cannot be reached ({type(e).__name__})")
        return EXIT_UNREACHABLE


if __name__ == "__main__":
    sys.exit(main())
