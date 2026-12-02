"""`python -m hub_worker.checks`: run the data checks (milestone M1).

    python -m hub_worker.checks --list
    python -m hub_worker.checks all --dry-run          bytes each check would scan; runs nothing
    python -m hub_worker.checks v1 statuses            run these checks
    python -m hub_worker.checks all --out <folder>     results elsewhere (default <private>/checks)

Settings: HUB_PRIVATE_DIR (with sources.json), HUB_BQ_PROJECT, HUB_BQ_CREDENTIALS,
HUB_BQ_LOCATION, HUB_BQ_TRANSCRIPT_TABLE (for V1 to V7), HUB_BQ_FACTS_MAX_BYTES (per query) and
HUB_BQ_TOTAL_MAX_BYTES (this process). Each query is dry-run first; a check that would pass a
cap is refused. Each check writes `<folder>/<check>.json` (aggregates and counts only) and prints
one line. Exit codes: 0 all requested checks ran (or were skipped as not configured), 1 a check
failed, 2 a setting or private file is missing.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hub_worker.checks import BY_NAME, CHECKS, Check, CheckContext, CheckNotConfigured
from hub_worker.config import ConfigError, _get, load_settings
from hub_worker.private_content import PrivateContentError
from hub_worker.sources.bq_runner import (
    BigQueryClient,
    BigQueryRunner,
    GoogleBigQueryClient,
    SourceError,
    make_google_client,
)
from hub_worker.sources.facts_config import load_facts_sources
from hub_worker.sources.settings import BigQueryConnection, load_bq_connection, load_facts_query_settings
from hub_worker.status_map import StatusMap

ClientFactory = Callable[[BigQueryConnection], BigQueryClient]


def google_client(conn: BigQueryConnection) -> BigQueryClient:
    return GoogleBigQueryClient(make_google_client(conn.project, conn.credentials_path, conn.location))


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hub_worker.checks", description="Persona Hub data checks (milestone M1)"
    )
    p.add_argument("names", nargs="*", help="check names, or 'all'")
    p.add_argument(
        "--dry-run", action="store_true", help="report the bytes each check would scan, run nothing"
    )
    p.add_argument("--out", type=Path, default=None, help="folder for the results (default <private>/checks)")
    p.add_argument("--list", action="store_true", help="list the checks")
    return p


def _out_dir(arg: Path | None, private_dir: Path) -> Path:
    out = (arg if arg is not None else private_dir / "checks").expanduser().resolve()
    if "private.example" in out.parts:
        raise ConfigError("results may not be written into private.example (a tracked folder)")
    return out


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    client_factory: ClientFactory = google_client,
    out: Callable[[str], None] = print,
) -> int:
    args = _parser().parse_args(argv)
    if args.list:
        for c in CHECKS:
            out(f"{c.name:12} {c.title}")
        return 0
    names = [c.name for c in CHECKS] if args.names in (["all"], []) else list(args.names)
    unknown = [n for n in names if n not in BY_NAME]
    if unknown:
        out(f"unknown check(s): {', '.join(unknown)}; --list shows them")
        return 2
    try:
        settings = load_settings(env)
        cfg = load_facts_sources(settings.private_dir)
        if cfg is None:
            raise ConfigError(f"no sources.json in the private directory {settings.private_dir}")
        conn = load_bq_connection(env)
        limits = load_facts_query_settings(env)
        transcript_table = _get(os.environ if env is None else env, "HUB_BQ_TRANSCRIPT_TABLE", None)
        try:
            status_map: StatusMap | None = StatusMap.load(settings.private_dir)
        except PrivateContentError:
            status_map = None
        folder = settings.private_dir if args.dry_run else _out_dir(args.out, settings.private_dir)
    except (ConfigError, PrivateContentError) as e:
        print(f"hub_worker.checks: {e}", file=sys.stderr)
        return 2

    ctx = CheckContext(cfg, transcript_table, location=conn.location, status_map=status_map)
    runner = BigQueryRunner(
        client_factory(conn), conn.location, limits.max_bytes_per_query, limits.max_bytes_total
    )
    failed = 0
    for name in names:
        check = BY_NAME[name]
        try:
            queries = check.build(ctx)
        except (CheckNotConfigured, PrivateContentError, ConfigError) as e:
            out(f"{name}: skipped, not configured ({e})")
            continue
        if args.dry_run:
            failed += _dry(check, queries, runner, out)
        else:
            failed += _run(check, ctx, queries, runner, folder, out)
    out(f"total: {runner.used_bytes:,} bytes billed or processed in this process")
    return 1 if failed else 0


def _dry(
    check: Check, queries: list[tuple[str, str, Any]], runner: BigQueryRunner, out: Callable[[str], None]
) -> int:
    parts, total = [], 0
    for qname, sql, params in queries:
        try:
            b = runner.dry_run(qname, sql, params)
        except SourceError as e:
            out(f"{check.name}: dry run FAILED at {qname}: {e}")
            return 1
        total += b
        parts.append(f"{qname} {b:,}")
    out(f"{check.name}: dry run {total:,} bytes ({total / 1e9:.3f} GB) [{'; '.join(parts)}]")
    return 0


def _run(
    check: Check,
    ctx: CheckContext,
    queries: list[tuple[str, str, Any]],
    runner: BigQueryRunner,
    folder: Path,
    out: Callable[[str], None],
) -> int:
    results: dict[str, list[dict[str, Any]]] = {}
    runner.take_stats()
    try:
        for qname, sql, params in queries:
            results[qname] = runner.query(qname, sql, params)
        result = check.reduce(ctx, results)
    except (SourceError, CheckNotConfigured) as e:
        out(f"{check.name}: FAILED: {e}")
        return 1
    stats = runner.take_stats()
    doc = {
        "check": check.name,
        "title": check.title,
        "ran_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "queries": [{"name": s.name, "dry_run_bytes": s.dry_run_bytes, "bytes_processed": s.bytes_processed,
                     "bytes_billed": s.bytes_billed, "rows": s.rows} for s in stats],
        "result": result,
    }  # fmt: skip
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{check.name}.json"
    path.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    billed = sum(s.bytes_billed for s in stats)
    out(f"{check.name}: {check.summary(result)} [{billed:,} bytes billed]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
